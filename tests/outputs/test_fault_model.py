"""What the output engine has to survive, all of it: the fault model (docs/design/output-safety-plan.md), run.

Each scenario is what programs do with a supply or a load. It is run once without a fault, and then once for every
fault of the model at every single exchange with the instrument:

* a command is ignored; it is carried out late (after the next exchange, after the third, or just before the profile's
  `late_command_window_s` is over); the connection fails before it arrived, or after it was carried out;
* a reply is lost, or garbled; or a state report says OFF, once, while the output is on;
* the service dies, just before or just after that command arrived, and is started again with what it had on record.

And all of that again on an instrument that ignores its first OFF, and on one that ignores every OFF. A program either
goes on after an error, or stops at it (an abnormal end). In every case:

1. An output that is on in the end is on because a program was told so and nobody has asked for it to be off since;
   or its OFF is owed, visibly and on record. After a restart: it had been left on by a program that ended, or its OFF
   is owed. And what a program was told is on stays on, until somebody asks for it to be off or that program ends
   abnormally. (Exceptions: a late OFF that arrives after all; a request of that program that had to switch it off
   for a while, and fails; a restoration that says so, or whose block had switched it on, also if its program ends
   before the end of the block. And an ON that was told after an earlier one that is still in doubt goes off at any
   end: `docs/design/output-safety-plan.md`.)
2. What is said to be off (an answer, a result `confirmed`) is off at that moment; what is said to be on is on.
3. No ON goes out for an output that was to be off, unless a program asks for it to be on after that; no setting reaches
   it while it is on (a program that was told that its own OFF failed may go on); a load's mode is never changed while
   it is on.
4. The engine goes on working, and every call has an outcome that is the engine's own.

Judged from the simulated instrument, never from what the engine thinks of it. An instrument that goes on saying OFF
while it is on is outside the model (docs/known-issues.md, K22): no software can tell."""
from __future__ import annotations

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, ScopeTimeout
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

SUPPLY, LOAD = "siglent-spd3303x", "siglent-sdl1020x"
ANY = ("dies-before", "dies-after")
WRITES = ("ignored", "late-1", "late-3", "late-limit", "lost-before", "lost-after", *ANY)
QUERIES = ("reply-lost", "garbled", *ANY)


class _Clock:
    """Virtual time, in which a late command arrives when it is due, also in the middle of a wait."""

    def __init__(self) -> None:
        self.now, self.due, self.deliver = 1000.0, None, None

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        end = self.now + max(0.0, s)
        if self.due is not None and self.due <= end:
            self.now, self.due = max(self.now, self.due), None
            self.deliver()
        self.now = end


class World:
    """One run: the instrument with its faults (exchange -> fault), the engine, and programs that acknowledge what they
    are told."""

    def __init__(self, model: str, base: str, faults: dict[int, str], stops: bool) -> None:
        self.profile = REGISTRY.get(model).profile
        self.sim, self.clock, self.record = SimInstrument(self.profile), _Clock(), ([], None)
        self.clock.deliver = self._late
        self.dead = False                       # the service: nothing it does reaches anything any more
        self.engine = self._start()
        self.load = model == LOAD
        self.base, self.faults, self.stops = base, faults, stops
        self.heard: list[str] = []
        self.kinds: list[str] = []              # of every exchange: "write", "query" or "state"
        self.late_in: int | None = None         # exchanges until a late command is carried out
        self.quiet = False                      # no more faults
        self.offs = 0
        # was asked to be off, and not to be on since -> by whom (None: not by a program for itself)
        self.to_be_off: dict[str, set[str | None]] = {}
        self.on_before: dict[str, set[str]] = {}    # a block -> what was on before it, and not switched off in it
        self.block: tuple[str, str] = ("", "")  # the open one: whose, and its handle
        self.by_block: set[str] = set()         # what it has switched on
        self.off_in_block: set[str] = set()     # what was on before it, and its program switched off in it (or it
                                                # was on before it only because its OFF had not worked yet)
        self.restoring: set[str] = set()        # to be off before anything is set, during a restoration
        self.now: tuple[str, str, str] = ("", "", "")   # the request being done: what, whose, which output
        self.left_on = False                    # (an OFF) its output had been left on by a program that ended
        self.late_off: set[str] = set()         # went off by an OFF that arrived late, during this request
        self.either: set[str] = set()           # on or off, both are right: the service died while its program was
                                                # ending; or a restoration failed for it; or an ON before was in doubt
        self.sent_on: set[str] = set()          # an ON of it went out in this request
        self.sent_off: set[str] = set()         # an OFF
        self.doubt: set[str] = set()            # ... in one that failed, and it was not seen to be off since
        # its program was told it is on, and nobody asked for OFF since -> that program (None: it left it on)
        self.told_on: dict[str, str | None] = {}
        self.problems: list[str] = []
        self.channels = [ch for ch in self.engine._outputs if self.engine._outputs[ch].reportable]
        self.sim.hook = self._hook

    # ---- the service --------------------------------------------------------------------------------
    def _start(self, records=None, latch=None) -> OutputEngine:
        def alive() -> bool:
            return not self.dead or records is not None

        def on_state(*record) -> None:
            if alive():
                self.record = record

        def connect(timeout_ms: int = 3000):
            if not alive():
                raise DsoError("the service is dead")
            return self.sim.connect(timeout_ms)
        return OutputEngine(compiled(self.profile), connect, instrument_id="bench", clock=self.clock,
                            sleep=self.clock.sleep, on_state=on_state, inherited=records, latch=latch)

    def _die(self, conn) -> None:
        self.dead = conn.lost = True
        for ch in [ch for ch, s in self.told_on.items() if s is not None]:
            if self.now[:2] == ("end", self.told_on.pop(ch)):       # nobody answers for it any more
                self.either.add(ch)
        if self.now[0] in ("on", "set") and self.now[2] in self.told_on:
            self.either.add(self.now[2])        # left on by a program that ended, and another one was taking it over
            del self.told_on[self.now[2]]
        if self.now[0] == "off" and self.left_on:
            self.told_on[self.now[2]] = None    # (not on record yet, and nobody was told that it is off)
        raise DsoError("the service is dead")

    # ---- the instrument -----------------------------------------------------------------------------
    def _hook(self, cmd: str, conn) -> None:
        if self.dead and not self.quiet:
            conn.lost = True
            raise DsoError("the service is dead")
        i = len(self.heard)
        self.heard.append(cmd)
        self.kinds.append("write" if not cmd.split()[0].endswith("?") else
                          "state" if cmd == self.engine.profile.state_query(self.channels[0]) else "query")
        self._check_write(cmd)
        if self.late_in is not None:
            self.late_in -= 1
            if self.late_in == 0:
                self.late_in, self.clock.due = None, None
                self._late()
        if self.quiet:
            return
        is_off = any(cmd == self.engine.profile.switch_command(ch, False) for ch in self.channels)
        if is_off:
            self.offs += 1
            if self.base == "every-off-ignored" or self.base == "first-off-ignored" and self.offs == 1:
                self.sim.ignore(cmd)
        f = self.faults.get(i)
        if f is not None:
            self._go_wrong(f, cmd, conn)

    def _go_wrong(self, f: str, cmd: str, conn) -> None:
        if f.startswith("dies"):
            if f == "dies-after":
                self.sim._execute(conn, cmd, reply=False)
            self._die(conn)
        elif f == "ignored":
            self.sim.ignore(cmd)
        elif f.startswith("late"):
            self.sim.delay(cmd)
            due = self.clock.now + self.engine.profile.late_command_window_s - 0.01
            self.clock.due = due if self.clock.due is None else min(due, self.clock.due)
            if f != "late-limit":
                self.late_in = min(int(f[-1]) + 1, self.late_in or 9)
        elif f in ("lost-before", "lost-after"):
            if f == "lost-after":
                self.sim._execute(conn, cmd, reply=True)
            conn.lost = True
            raise DsoError("the cable")
        elif f == "reply-lost":
            self.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
        elif f == "garbled":
            self.sim.reply(cmd, "#?!")
        elif f == "false-off":
            self.sim.reply(cmd, "0" if self.load else "0x00")

    def _on(self, ch: str) -> bool:
        return self.sim.load_on if ch == LOAD_INPUT else self.sim.outputs[ch].on

    def _check_write(self, cmd: str) -> None:
        what, who, which = self.now
        for ch in self.channels:
            setting = (":LEVel:" in cmd or "FUNCtion" in cmd) if self.load else cmd.startswith((f"{ch}:VOLT",
                                                                                              f"{ch}:CURR"))
            if cmd == self.engine.profile.switch_command(ch, True):
                if ch in self.to_be_off and (what, which) != ("on", ch):
                    self.problems.append(f"{cmd!r} went out in {self.now}, and {ch} was to be off")
                self.to_be_off.pop(ch, None)
                self.restoring.discard(ch)
                self.sent_on.add(ch)
            elif cmd == self.engine.profile.switch_command(ch, False):
                self.sent_off.add(ch)
            elif setting and "?" not in cmd and self._on(ch):
                off_for = self.to_be_off.get(ch, set()) - ({who} if what in ("on", "set") else set())
                if off_for or ch in self.restoring or "FUNCtion" in cmd:
                    self.problems.append(f"{cmd!r} reached {ch} in {self.now} while it was on")

    def _late(self) -> None:
        """What was on its way arrives now."""
        on = [ch for ch in self.channels if self._on(ch)]
        self.sim.run_delayed()
        for ch in on:
            if not self._on(ch):
                self.late_off.add(ch)
                self.told_on.pop(ch, None)

    # ---- programs --------------------------------------------------------------------------------------
    def open(self, name: str, **kw) -> str:
        return self.engine.open_session(name, pid=1, **kw)

    def _try(self, fn, *, stops: bool | None = None, now: tuple[str, str, str] = ("", "", "")):
        self.now = now
        self.late_off.clear()
        self.sent_on.clear()
        self.sent_off.clear()
        try:
            got = None if self.dead else fn()
            if self.dead:
                raise DsoError("the service is dead")
            return got
        except DsoError as exc:
            if self.stops if stops is None else stops:
                raise
            return exc

    def _told(self, session: str, got) -> None:
        if isinstance(got, Exception):
            return
        for ch, _gen in got.on:
            if not self._on(ch):
                if ch not in self.late_off:
                    self.problems.append(f"told that {ch} is on, and it is off")
                continue
            self.told_on[ch] = session
            self.to_be_off.pop(ch, None)
            if self.block[0] == session and ch not in self.on_before[self.block[1]] | self.off_in_block:
                self.by_block.add(ch)
            self.either.discard(ch)
            if ch in self.doubt:
                del self.told_on[ch]
                self.either.add(ch)
        if got.on:
            self.engine.acknowledge_on(session, got.on)

    def _apply(self, what: str, s: str, ch: str, **kw):
        e, ch = self.engine, LOAD_INPUT if self.load else ch
        got = self._try(lambda: e.apply_load(s, e.auth(s), **kw) if self.load else e.apply(s, e.auth(s), ch, **kw),
                        now=(what, s, ch), stops=False)
        if isinstance(got, Exception):
            self._left_off()
            self.doubt |= self.sent_on
            for ch in self.sent_off & set(self.told_on):
                del self.told_on[ch]            # still on: its OFF did not take, and is owed
                self.either.add(ch)
            if self.stops:
                raise got
        elif got.output.state == "off":
            self.doubt.discard(ch)
        return ch, got

    def _left_off(self, said: list[str] | None = None) -> None:
        """What a request had to switch off, and did not switch on again: it failed, or it says so."""
        for ch in [ch for ch in self.told_on if not self._on(ch)]:
            if said is not None and not any(ch in line for line in said):
                self.problems.append(f"{ch} was left off, and that was not said in {said}")
            del self.told_on[ch]

    def on(self, s: str, ch: str = "CH1", **kw) -> None:
        self._told(s, self._apply("on", s, ch, on=True, **kw)[1])

    def set(self, s: str, ch: str = "CH1", **kw) -> None:
        self._told(s, self._apply("set", s, ch, **kw)[1])

    def asked_off(self, *channels: str, by: str | None = None) -> None:
        for ch in () if self.dead else channels:        # (nobody hears it then)
            self.to_be_off.setdefault(ch, set()).add(by)
            self.left_on = self.told_on.pop(ch, by) is None
            if by == self.block[0] and ch in self.on_before[self.block[1]]:
                self.on_before[self.block[1]].discard(ch)
                self.off_in_block.add(ch)
            self.either.discard(ch)

    def off(self, s: str, ch: str = "CH1", **kw) -> None:
        self.asked_off(LOAD_INPUT if self.load else ch, by=s)
        ch, got = self._apply("off", s, ch, on=False, **kw)
        if not isinstance(got, Exception) and got.output.state == "off" and self._on(ch):
            self.problems.append(f"told that {ch} is off, and it is on")

    def results(self, results) -> None:
        for r in results:
            if r.outcome == "confirmed" and self._on(r.channel):
                self.problems.append(f"{r.channel} was confirmed off, and it is on")

    def begin(self, s: str) -> str | None:
        got = self._try(lambda: self.engine.begin_preserve(s, self.engine.auth(s)))
        if isinstance(got, Exception):
            return None
        self.block = (s, got)
        on = {ch for ch in self.channels if (self._on(ch) or ch in self.late_off) and ch not in self.to_be_off}
        unsure = on & (self.either | self.late_off)
        self.on_before[got] = on - unsure
        self.by_block.clear()
        self.off_in_block = unsure
        return got

    def finish(self, s: str, h: str | None, *, normal: bool = True) -> None:
        if h is None:
            return
        self.restoring.update(self.channels)
        self.block = ("", "")
        got = self._try(lambda: self.engine.finish_preserve(s, h, normal=normal), now=("finish", s, ""), stops=False)
        self.restoring.clear()
        if isinstance(got, Exception) or got.errors:
            self.doubt |= self.sent_on
        if isinstance(got, Exception):
            self._left_off()
            if self.stops:
                raise got
        else:
            for ch in [ch for ch in self.told_on if ch not in self.on_before[h] and not self._on(ch)]:
                del self.told_on[ch]
            self._left_off([*got.errors, *got.notes])
            for ch in [ch for ch in self.told_on if any(ch in line for line in got.errors)]:
                del self.told_on[ch]            # still on: untouched, or because its OFF did not take, which is owed
                self.either.add(ch)
        self._told(s, got)
        if not isinstance(got, Exception) and got.errors and self.stops:
            raise DsoError("; ".join(got.errors))

    def end(self, s: str, *, clean: bool, keeps: bool = False) -> None:
        """`keeps`: it was opened with `keep_outputs_on`."""
        if self.dead:
            return
        if not clean and not keeps:
            self.asked_off(*[ch for ch in self.channels if self.engine._outputs[ch].responsible == s])
        elif self.block[0] == s:                # in the middle of a block: what that switched on goes off
            self.asked_off(*[ch for ch, who in self.told_on.items() if who == s and ch in self.by_block])
            for ch in self.off_in_block & set(self.told_on):    # as it was before it, or as it was switched off in it
                del self.told_on[ch]
                self.either.add(ch)
        got = self._try(lambda: self.engine.end_session(s, clean=clean), stops=False, now=("end", s, ""))
        self.told_on = {ch: None if who == s else who for ch, who in self.told_on.items()}
        if isinstance(got, Exception):
            if not self.dead:
                self.problems.append(f"an end raised {got!r}")
        else:
            self.results(got)

    def program(self, name: str, body, **kw) -> None:
        """A script: its block, and the end it comes to."""
        s = self.open(name, **kw)
        try:
            body(s)
        except DsoError:
            self.end(s, clean=False)
        else:
            self.end(s, clean=True)

    # ---- in the end --------------------------------------------------------------------------------------
    def settle(self) -> list[str]:
        """Everything that was on its way has arrived, and somebody looks."""
        try:
            self.quiet = True
            if self.dead:
                self.engine.close()
                self.engine = self._start(*self.record)
            observer = self.open("observer")
            self.clock.sleep(self.engine.profile.late_command_window_s + 0.1)
            for _ in range(2):
                view = self.engine.status(observer, measure=False)
            for ch in self.told_on:
                if not self._on(ch):
                    self.problems.append(f"{ch} is off, though a program was told it is on and nobody asked for OFF")
            for ch in self.channels:
                o = view.output(ch)
                if not self._on(ch) or ch in self.told_on or ch in self.either:
                    continue
                if not (o.needs_off or o.contradicted):
                    self.problems.append(f"{ch} is on, and nobody owes its OFF: {o}")
                elif not [r for r in self.record[0] if r["channel"] == ch]:
                    self.problems.append(f"{ch} is on, and that is not on record")
            if not self.engine._thread.is_alive():
                self.problems.append("the engine has stopped")
            return self.problems
        finally:
            self.engine.close()


# ---- what programs do ---------------------------------------------------------------------------------------------
def on_and_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s, volts=12, amps=0.5), w.off(s)))


def left_on(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.set(s, volts=12, amps=0.5)))


def off_with_settings(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.off(s, volts=30, amps=2), w.on(s, "CH2"), w.off(s, "CH2")))


def crashes(w: World) -> None:
    def body(s):
        w.on(s)
        w.on(s, "CH2", volts=9)
        raise DsoError("a mistake in the script")
    w.program("A", body)


def restored(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.on(s, "CH2", volts=9)
        w.finish(s, h)
    w.program("A", body)


def restored_after_a_failure(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.on(s, "CH2", volts=9)
        w.finish(s, h, normal=False)
    w.program("A", body)


def switched_off_in_a_block(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.off(s)
        w.finish(s, h)
    w.program("A", body)


def stale_block(w: World) -> None:
    other = w.open("B")

    def body(s):
        w.on(s)
        h = w.begin(s)
        w.off(s)
        w.asked_off("CH2")
        w._try(lambda: w.engine.apply(other, None, "CH2", on=False))
        w.finish(s, h)
    w.program("A", body)
    w.end(other, clean=True)


def overridden(w: World) -> None:
    a, b = w.open("A"), w.open("B")
    w.stops, stops = False, w.stops
    w.on(a)
    w.on(a, "CH2")
    view = w.engine.view()
    if view.controller == a:
        w.asked_off("CH1", "CH2")
        got = w._try(lambda: w.engine.override(b, expected_controller=a, expected_epoch=view.epoch))
        if not isinstance(got, Exception):
            w.results(got.results)
    w.set(b, volts=30)
    w.set(a, volts=30, renew=True)
    w.stops = stops
    w.end(a, clean=True)
    w.end(b, clean=not stops)


def safe_state(w: World) -> None:
    a, b = w.open("A"), w.open("B")
    w.stops, stops = False, w.stops
    w.on(a)
    w.on(a, "CH2")
    w.asked_off("CH1", "CH2")
    stop = w._try(lambda: w.engine.safe_state(b))
    if not isinstance(stop, Exception):
        w.results(stop.results)
        w._try(lambda: w.engine.acknowledge_off(b, "CH3"))
        w._try(lambda: w.engine.rearm(b, stop.revision))
    w.set(b, volts=30)
    w.stops = stops
    w.end(a, clean=True)
    w.end(b, clean=not stops)


def a_load(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        w.set(s, mode="CR", level=10)
        w.off(s, mode="CV", level=5)
        w.on(s)
    w.program("A", body)


def a_load_restored(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        h = w.begin(s)
        w.set(s, mode="CR", level=10)
        w.finish(s, h)
        w.off(s)
    w.program("A", body)


def a_load_changed_after_its_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s, mode="CC", level=0.5), w.off(s), w.set(s, mode="CR", level=10)))


def a_block_after_its_off(w: World) -> None:
    def body(s):
        w.on(s)
        w.off(s)
        h = w.begin(s)
        w.set(s, volts=9)
        w.finish(s, h)
    w.program("A", body)


def switched_on_again(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.off(s), w.on(s, volts=9), w.set(s, volts=4)))


SCENARIOS = {f.__name__: (LOAD if f.__name__.startswith("a_load") else SUPPLY, f) for f in (
    on_and_off, left_on, off_with_settings, crashes, restored, restored_after_a_failure, switched_off_in_a_block,
    stale_block, a_block_after_its_off, overridden, safe_state, switched_on_again, a_load, a_load_restored,
    a_load_changed_after_its_off)}
BASES = ("obeys", "first-off-ignored", "every-off-ignored")


def run(name: str, base: str, stops: bool, faults: dict[int, str]) -> World:
    model, scenario = SCENARIOS[name]
    w = World(model, base, faults, stops)
    try:
        scenario(w)
    except BaseException as exc:  # noqa: BLE001 - nothing but the engine's own errors, and those are handled
        w.problems.append(f"the scenario raised {exc!r}")
    w.settle()
    return w


@pytest.mark.parametrize("stops", [False, True], ids=["goes-on", "stops"])
@pytest.mark.parametrize("base", BASES)
@pytest.mark.parametrize("name", SCENARIOS)
def test_every_fault_of_the_model_at_every_exchange(name, base, stops):
    plain = run(name, base, stops, {})
    assert not plain.problems, plain.problems
    wrong = []
    for at, kind in enumerate(plain.kinds):
        for fault in WRITES if kind == "write" else (*QUERIES, "false-off") if kind == "state" else QUERIES:
            w = run(name, base, stops, {at: fault})
            if w.problems:
                wrong.append(f"{fault} at {at} ({plain.heard[at]}): {'; '.join(w.problems)}")
    assert not wrong, f"{len(wrong)} of them:\n" + "\n".join(wrong[:12])
