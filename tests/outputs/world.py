"""The world the output engine lives in, for the tests of its fault model (`test_fault_model.py`, which says what the
rules are, and `test_random_programs.py`): a simulated supply or load that goes wrong as it is told to, a service that
can die and be started again with what it had on record, and programs that acknowledge what they are told.

It keeps an account of its own: of what programs asked for and were answered, of what arrived at the instrument, and of
what the instrument said (each reply, and whether it was true). `problems` is what does not fit it. The engine is asked
only what a program can ask it."""
from __future__ import annotations

from dataclasses import dataclass, field

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, ProtocolError, ScopeTimeout
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import NORMAL, ApplyResult, EngineStatus, OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

SUPPLY, LOAD = "siglent-spd3303x", "siglent-sdl1020x"
DIES = ("dies-before", "dies-after")
WRITES = ("ignored", "late-1", "late-3", "late-limit", "lost-before", "lost-after")
QUERIES = ("reply-lost", "garbled")
HOLDS_S = 3.0               # an output that reads ON again this soon after its OFF was confirmed goes off again by itself
WRONG = "says "             # a fault: the reply is this instead
BY_ITSELF = ("again", "undelivered", "recover")     # what the engine does without being asked for it


@dataclass(eq=False)
class _Late:
    """A command on its way: it is carried out after so many more exchanges, or when it is due, whichever is first."""

    due: float
    after: int | None = None


class Clock:
    """Virtual time, in which each late command arrives when it is due, also in the middle of a wait."""

    def __init__(self) -> None:
        self.now, self.late, self.deliver = 1000.0, [], None

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        end = self.now + max(0.0, s)
        while self.late:
            first = min(self.late, key=lambda one: one.due)
            if first.due > end:
                break
            self.now = max(self.now, first.due)
            self.deliver(first)
        self.now = end


class _Life:
    """One run of the service, until it dies: nothing it does after that reaches anything."""

    dead = False


class _Conn:
    """A connection as the engine has it. What it hears on it is noted."""

    def __init__(self, world: "World", conn) -> None:
        self._world, self._conn = world, conn

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def query(self, cmd: str) -> str:
        reply = self._conn.query(cmd)
        self._world._heard(self._conn.number, cmd, reply)
        return reply


@dataclass
class _Request:
    """What the service is doing now, and for whom."""

    what: str
    who: str = ""
    ch: str = ""
    wants: dict[str, dict[str, tuple]] = field(default_factory=dict)    # output -> setting -> what it may be at an ON
    mode_change: bool = False
    sent_on: set[str] = field(default_factory=set)
    sent_off: set[str] = field(default_factory=set)
    left_on: set[str] = field(default_factory=set)      # asked to be off now, and nobody answered for it any more
    was_either: set[str] = field(default_factory=set)   # asked to be off now, and until then on was right as well
    records: int = 0
    true_at: int = 0            # the exchange in which the instrument last told the truth about its outputs, before the
                                # answer (what the engine does by itself after that is no part of it)

    def __str__(self) -> str:
        return f"{self.what} {self.ch} ({self.who})"


@dataclass
class _Doubt:
    """An ON that went out and was not seen to land by who sent it: it may still."""

    sent: float
    counts_from: float          # (a link that failed after it: from then on nothing more of it can arrive)
    request: _Request
    link: int
    job: object                 # what the engine was doing when it sent it: only that can still see it land for its
                                # program (what it does by itself after that has been answered cannot)
    unclear: bool = False       # it is a matter of care whether it still may (`World._is_known`)


@dataclass
class _Block:
    who: str
    handle: str
    on_before: set[str]         # and nobody has asked for it to be off since
    unsure: set[str]            # on before it, or to be off: both are right
    saved: dict[str, dict[str, tuple]]
    switched_on: set[str] = field(default_factory=set)  # by its program in it (not one that a change of mode only
                                                        # put back)
    put_off: set[str] = field(default_factory=set)      # by its program in it, or by others after that had switched it
                                                        # on, and no program has asked for ON since: if it is on all the
                                                        # same, and is put back on, the block may count it as its own
    interrupted: set[str] = field(default_factory=set)  # switched off in it for a change that failed, or by an OFF that
                                                        # came late: an ON after that is one of the block


class World:
    """`faults`: exchange -> what goes wrong with it (`WRITES`, `QUERIES`, `DIES`, or `WRONG` and a reply). `dies_at`: the
    write of the record at which the service dies, and whether before or after it. `lost_answer`: the request whose
    answer never reaches its program, which ends by that. `stops`: programs stop at an error. `keeps`: they are opened
    with `keep_outputs_on`."""

    def __init__(self, model: str, base: str = "obeys", faults=None, *, stops: bool = False, keeps: bool = False,
                 lost_answer: int | None = None, dies_at: tuple[int, str] | None = None) -> None:
        self.profile = REGISTRY.get(model).profile
        self.commands = compiled(self.profile)
        self.load = model == LOAD
        self.sim, self.clock = SimInstrument(self.profile), Clock()
        self.clock.deliver = lambda one: self._late(one, len(self.sent) + 0.5)
        self.window = self.commands.late_command_window_s
        self.channels = [ch for ch in self.commands.outputs if self.commands.reportable(ch)]
        self.blind = [ch for ch in self.commands.outputs if ch not in self.channels]    # that cannot report themselves
        self.all = [*self.channels, *self.blind]
        self.state_query = self.commands.state_query(self.channels[0])
        self.base, self.faults, self.stops, self.keeps = base, faults if faults is not None else {}, stops, keeps
        self.lost_answer, self.dies_at = lost_answer, dies_at
        # -- what happened
        self.sent: list[str] = []               # every exchange
        self.options: list[tuple[str, ...]] = []    # and what could have gone wrong with it
        self.records = 0                        # how often the record was written
        self.answers = 0                        # how many answers programs waited for
        self.record: tuple = ([], None)
        self.said: dict[str, list[str]] = {}    # a kind of setting -> what it was, or was asked to be, as it is said
        self.lying = False                      # the reply on its way is not true
        self.quiet = False                      # nothing goes wrong any more
        self.has_to_obey = False                # so little goes wrong that what is to be off has to be off in the end
        self.offs = 0
        self.problems: list[str] = []
        # -- the account
        self.now = self.asked = _Request("")    # what is asked for now (nothing), and what was asked for last
        self.to_be_off: dict[str, set[str | None]] = {}     # and not asked to be on since -> by whom (None: not by a
                                                            # program for itself)
        self.told_on: dict[str, str | None] = {}    # and nobody asked for OFF since -> its program (None: it ended, and
                                                    # left it on)
        self.either: set[str] = set()           # on or off, both are right
        self.missed: set[str] = set()           # told that ON went out to it, by one that cannot say whether it is on
        self.made: dict[str, dict] = {ch: {} for ch in self.all}    # settings that a program was told are made, and
                                                                    # nobody asked for others since
        self.block: _Block | None = None
        self.doubts: dict[str, list[_Doubt]] = {ch: [] for ch in self.all}
        self.gone: set[str] = set()             # programs that ended
        self.keeping: dict[str, bool] = {}
        # -- what the instrument said, and did by itself
        self.said_last: tuple = (None, 0, 0)    # of its outputs, how often in a row, on which link
        self.true_at = 0                        # the exchange in which it last told the truth about its outputs
        self.replies: list[tuple[float, dict[str, bool], bool]] = []    # each time it spoke of them: when, what it said,
                                                                        # and whether that was true
        self.switched_at: dict[str, float] = {}     # when ON or OFF went out to it last
        self.hidden: set[str] = set()           # soon after its OFF it is on again, and the last reply said OFF
        self.went_off: dict[str, float] = {}    # by an OFF that came late: when, counted in exchanges
        self.came_on: dict[str, float] = {}     # by itself, although its OFF had worked
        self.was_back: dict[str, float] = {}    # the same, once that counts as if a person had switched it on
        self.off_sent: dict[str, tuple[float, int]] = {}    # when OFF last arrived, and on which link, if no ON has since
        self.had_off: set[str] = set()          # it answered after its last OFF, on the same link: it has had that
        self.unseen: set[str] = set()           # an ON went out, and it was not seen to be on since: that it says it is
                                                # off is no proof
        self.confirmed: dict[str, float] = {}   # when that was seen to have worked
        self.unsteady = ""                      # the output whose first OFF does not hold
        self.has_to_go: set[str] = set()        # it was seen to be on again soon after that
        self.lives: dict[int, _Life] = {}
        self.sim.hook = self._arrives
        self.life = _Life()
        self.engine = self._start()

    # ---- the service --------------------------------------------------------------------------------
    def _start(self, records=None, latch=None) -> OutputEngine:
        life = self.life

        def on_state(*record) -> None:
            if life.dead:
                raise DsoError("the service is dead")
            at, self.records = self.records, self.records + 1
            dies = None if self.quiet or self.dies_at is None or self.dies_at[0] != at else self.dies_at[1]
            if dies == "dies-before":
                self._die(at_record=True)
            self.record = record
            self.now.records += 1
            if dies == "dies-after":
                self._die()

        def connect(timeout_ms: int = 3000) -> _Conn:
            if life.dead:
                raise DsoError("the service is dead")
            conn = self.sim.connect(timeout_ms)
            self.lives[conn.number] = life
            return _Conn(self, conn)
        return OutputEngine(self.commands, connect, instrument_id="bench", clock=self.clock, sleep=self.clock.sleep,
                            on_state=on_state, inherited=records, latch=latch)

    def _die(self, *, at_record: bool = False) -> None:
        self.life.dead = True
        n = self.now
        for ch, who in list(self.told_on.items()):
            if who is None:                     # left on by a program that ended: is it as it was, or somebody's again?
                if ch in n.sent_off | n.sent_on or n.what in ("on", "set") and n.ch == ch:
                    self.either.add(ch)
                    del self.told_on[ch]
            else:                               # its program is gone with the service: it is owed
                del self.told_on[ch]
                if n.what == "end" and n.who == who:
                    self.either.add(ch)         # (or that end had come first)
        if at_record:                           # (what the write was about: nobody knows. One that was seen to be on
                                                # again, and is not on record as such, has yet to be seen)
            self.has_to_go &= {r["channel"] for r in self.record[0] if r["needs_off"]}
            self.came_on.update({ch: len(self.sent) + 0.5 for ch in self.came_on if ch not in self.has_to_go})
        if at_record and n.records == 0 and not n.sent_off:
            for ch in n.left_on:                # nobody has heard that it is to be off
                self.told_on[ch] = None
                self.to_be_off.pop(ch, None)
            for ch in n.was_either:
                self.either.add(ch)
                self.to_be_off.pop(ch, None)
        self.block = None
        self.confirmed.clear()                  # (a service that is back does not know what the one before it saw)
        self.hidden.clear()                     # (nor what it was told, and could not ask again)
        raise DsoError("the service is dead")

    def restart(self) -> None:
        """The service is started again, with what it had on record. The programs of before are gone."""
        while self.life.dead:
            self.engine.close()
            for ch in self.all:
                for d in self.doubts[ch]:
                    d.counts_from = self.clock.now
            self.gone.update(self.keeping)
            self.now, self.life = _Request("restart"), _Life()
            self.engine = self._start(*self.record)
            self._idle()

    def _idle(self) -> None:
        """Wait until it has done everything it has to, also what it does by itself."""
        self.engine._submit(engine_module._Job(NORMAL, "idle", lambda _job: None)).result(60)

    # ---- the instrument -----------------------------------------------------------------------------
    def is_on(self, ch: str) -> bool:
        return self.sim.load_on if ch == LOAD_INPUT else self.sim.outputs[ch].on

    def settings(self, ch: str) -> dict:
        if self.load:
            return {"mode": self.sim.load_mode, "level": self.sim.levels[self.sim.load_mode]}
        return {"volts": self.sim.outputs[ch].v_set, "amps": self.sim.outputs[ch].i_set}

    def _arrives(self, cmd: str, conn) -> None:
        """(the simulator's hook) A command or a question has reached the instrument, and is about to be carried out."""
        if self.lives[conn.number].dead:
            conn.lost = True
            raise DsoError("the service is dead")
        self.sent.append(cmd)
        self.options.append(self._can_go_wrong(cmd))
        self._judge(cmd, conn.number)
        for one in [one for one in self.clock.late if one.after is not None]:
            one.after -= 1
            if one.after == 0:
                self._late(one, len(self.sent) - 0.5)
        if self.quiet:
            return
        off = [ch for ch in self.all if cmd == self.commands.switch_command(ch, False) and self.is_on(ch)]
        fault, ignored = self.faults.get(len(self.sent) - 1), False
        if off:
            self.offs += 1
            self.unsteady = self.unsteady or off[0]
            ignored = self.base == "every-off-ignored" or self.base == "first-off-ignored" and self.offs == 1
        if fault is not None and not (ignored and (fault == "ignored" or fault.startswith("late"))):
            self._go_wrong(fault, cmd, conn, ignored)
        if ignored:
            self.sim.ignore(cmd)

    def _can_go_wrong(self, cmd: str) -> tuple[str, ...]:
        """The faults of the model for this exchange: with a question, also each reply that would be believed."""
        kind, _, value = cmd.partition(" ")
        key = kind.rstrip("?") if self.load else kind.rstrip("?").split(":")[-1]    # (the same of every channel)
        said = self.said.setdefault(key, [])
        if not kind.endswith("?"):
            if not any(cmd == self.commands.switch_command(c, on) for c in self.all for on in (True, False)):
                try:
                    value = f"{float(value):.4f}"
                except ValueError:
                    pass                        # (a mode)
                if value in said:
                    said.remove(value)
                said.append(value)
            return (*WRITES, *DIES)
        truth = self.sim._interpret(cmd) if cmd != self.state_query else None   # (that one may count what it is asked)
        if cmd == self.state_query:
            wrong = self._other_states()
        elif cmd == "*IDN?":
            wrong = [truth.replace("SIM-001", "SIM-009")]
        elif "MEASure" in cmd or truth is None:
            wrong = []                          # (only shown)
        else:
            if truth not in said:
                said.append(truth)
            wrong = [text for text in said if text != truth][-3:]
        return (*QUERIES, *DIES, *(WRONG + text for text in wrong))

    def _other_states(self) -> list[str]:
        if self.load:
            return ["0" if self.sim.load_on else "1"]
        bits = {ch: 1 << bit for ch, bit in self.profile.commands["read_output_state"].bitmask.items()}
        truth = sum(bits[ch] for ch in self.channels if self.is_on(ch))
        return [f"0x{r:04X}" for r in (0, *bits.values(), sum(bits.values())) if r != truth]

    def _go_wrong(self, fault: str, cmd: str, conn, ignored: bool) -> None:
        """`ignored`: the instrument does not do it anyway, if it gets there."""
        if fault.startswith("dies"):
            if fault == "dies-after" and not ignored:
                self.sim._execute(conn, cmd, reply=False)
            conn.lost = True
            self._die()
        elif fault == "ignored":
            self.sim.ignore(cmd)
        elif fault.startswith("late"):
            self.sim.delay(cmd)
            self.clock.late.append(_Late(self.clock.now + self.window - 0.01,
                                         None if fault == "late-limit" else int(fault[-1]) + 1))
        elif fault in ("lost-before", "lost-after"):
            if fault == "lost-after" and not ignored:
                self.sim._execute(conn, cmd, reply=True)
            conn.lost = True
            self._link_failed()
            raise DsoError("the cable")
        elif fault == "reply-lost":
            self.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
            self._link_failed()
        elif fault == "garbled":
            self.lying = True
            self.sim.reply(cmd, "#?!")
        else:
            assert fault.startswith(WRONG), fault
            self.lying = True
            self.sim.reply(cmd, fault.removeprefix(WRONG))

    def _link_failed(self) -> None:
        self.hidden.clear()
        for ch in self.all:
            for d in self.doubts[ch]:
                if d.request is self.now:
                    d.counts_from = self.clock.now

    def _late(self, one: _Late, at: float) -> None:
        """A command that was on its way arrives now (`at`, counted in exchanges)."""
        on = {ch for ch in self.all if self.is_on(ch)}
        which = self.clock.late.index(one)      # (the simulator has them in the same order)
        self.clock.late.pop(which)
        self.sim.run_delayed(which)
        for ch in on:
            if not self.is_on(ch):
                self.went_off[ch] = at
                if ch in self.blind and ch in self.told_on:
                    self.missed.add(ch)         # (nor can anybody know: its program goes on answering for it)
                else:
                    self.told_on.pop(ch, None)  # nobody can help that
                if self.block is not None and ch not in self.now.sent_off:     # (else it is what this request wanted)
                    self.block.interrupted.add(ch)
        for ch in self.channels:
            if self.is_on(ch) and ch not in on and not self.doubts[ch]:
                self.came_on[ch] = at           # this ON was seen to land before it did: it was on for another reason

    def _heard(self, link: int, cmd: str, reply: str) -> None:
        true, self.lying = not self.lying, False
        self.had_off.update(ch for ch in self.blind if self.off_sent.get(ch, (0, None))[1] == link)
        if cmd != self.state_query:
            return
        try:
            states = {ch: self.commands.parse_state(ch, reply) for ch in self.channels}
        except ProtocolError:
            self.hidden.clear()                 # (whatever it says next, it is asked again)
            return
        if true:
            self.true_at = len(self.sent)
            if self.engine._job is None or self.engine._job.kind not in BY_ITSELF:
                self.now.true_at = len(self.sent)
        self.replies.append((self.clock.now, states, true))
        self._on_again(states, true)
        was, times, where = self.said_last
        self.said_last = (states, times + 1 if (was, where) == (states, link) else 1, link)
        if self.said_last[1] >= 2:
            self.had_off.update(ch for ch, (_at, sent_on) in self.off_sent.items() if sent_on == link)
            for ch, on in states.items():
                self._is_known(ch, on, link)

    def _on_again(self, states: dict[str, bool], true: bool) -> None:
        """An output that came on again soon after its OFF was seen to have worked: one reply that says so is enough for
        it to go off again, and one that hides it is not to be the last. Seen later than that for the first time, it
        is as if somebody had switched it on at the instrument: on or off, both are right (docs/known-issues.md, K23)."""
        self.hidden = {ch for ch in self.hidden if self.is_on(ch)}      # (else it went off since, and that was heard)
        for ch in [ch for ch in self.came_on if self.is_on(ch)]:
            if self.clock.now - self.confirmed.get(ch, -HOLDS_S) < HOLDS_S:
                if states[ch]:
                    self.has_to_go.add(ch)
                    self.hidden.discard(ch)
                else:
                    self.hidden.add(ch)
            elif states[ch] and ch not in self.has_to_go:
                self.was_back[ch] = self.came_on.pop(ch)
                self.to_be_off.pop(ch, None)
                self.either.add(ch)

    def _is_known(self, ch: str, on: bool, link: int) -> None:
        """Two replies in a row were the same, and said so."""
        now, doubts = self.clock.now, self.doubts[ch]
        if on:
            if not self.is_on(ch) and self.block is not None and ch in self.block.interrupted:
                self.block.interrupted.discard(ch)      # it had just gone off, and one reply was not true: nobody can
                self.block.unsure.add(ch)               # know that it was off at all
            if doubts and doubts[-1].job is self.engine._job and doubts[-1].link == link:
                doubts.pop()                    # it landed, and who sent it saw that
            self.unseen.discard(ch)
            return
        if ch in self.off_sent:
            sent, sent_on = self.off_sent[ch]
            for d in list(doubts):              # an OFF that went out once it could not land any more ends it, if that is
                                                # seen by who sent the OFF, on the link it went out on
                if sent >= d.counts_from + self.window - 1e-6 and ch in self.now.sent_off and sent_on == link:
                    doubts.remove(d)
                elif sent >= d.sent + self.window - 1e-6:
                    d.unclear = True
            if ch not in self.unseen and not doubts:
                self.confirmed[ch] = now
            if self.base == "first-off-does-not-hold" and ch == self.unsteady and self.offs == 1 and not self.quiet:
                self.offs += 1
                self.sim._physical(ch, True, kind="front")
                self.came_on[ch] = len(self.sent) + 0.5

    # ---- the rules for what goes out ------------------------------------------------------------------
    def _judge(self, cmd: str, link: int) -> None:
        n = self.now
        for ch in self.all:
            if cmd in (self.commands.switch_command(ch, True), self.commands.switch_command(ch, False)):
                self.switched_at[ch] = self.clock.now
                self.hidden.discard(ch)
            if cmd == self.commands.switch_command(ch, True):
                self._judge_on(n, ch, link)
            elif cmd == self.commands.switch_command(ch, False):
                if ch in self.told_on and n.what != "finish" and not n.mode_change:
                    self.problems.append(f"OFF went out to {ch} in {n}, and nobody had asked for that")
                n.sent_off.add(ch)
                self.off_sent[ch] = self.clock.now, link
                self.had_off.discard(ch)
                self.said_last = (None, 0, 0)
                if ch in self.blind:            # (nothing it says can end them: only that it goes out late enough)
                    for d in self.doubts[ch]:
                        d.unclear = d.unclear or self.clock.now >= d.sent + self.window - 1e-6
            elif self._is_setting_of(cmd, ch) and self.is_on(ch) and (
                    n.what == "off" or self.came_on.get(ch, 0) <= self.true_at):    # (an OFF with settings looks first)
                off_for = self.to_be_off.get(ch, set()) - ({n.who} if n.what in ("on", "set") else set())
                if off_for or n.what == "finish" and ch not in n.sent_on or "FUNCtion" in cmd:
                    self.problems.append(f"{cmd!r} reached {ch} in {n} while it was on")

    def _is_setting_of(self, cmd: str, ch: str) -> bool:
        if "?" in cmd:
            return False
        return (":LEVel:" in cmd or "FUNCtion" in cmd) if self.load else cmd.startswith((f"{ch}:VOLT", f"{ch}:CURR"))

    def _judge_on(self, n: _Request, ch: str, link: int) -> None:
        asked = (n.what == "on" and n.ch == ch or n.what == "set" and n.mode_change
                 or n.what == "finish" and ch in n.wants)
        if not asked or ch in self.to_be_off and n.what != "on":
            self.problems.append(f"ON went out to {ch} in {n}, and it was to be off")
        if ch in n.sent_on:
            self.problems.append(f"ON went out twice to {ch} in {n}")
        has = self.settings(ch)
        for name, values in n.wants.get(ch, {}).items():
            if has[name] not in values:
                self.problems.append(f"ON went out to {ch} in {n} at {name} {has[name]}, not {values}")
        n.sent_on.add(ch)
        self.to_be_off.pop(ch, None)
        self.has_to_go.discard(ch)
        self.unseen.add(ch)
        self.missed.discard(ch)
        self.said_last = (None, 0, 0)
        for account in (self.off_sent, self.came_on):
            account.pop(ch, None)
        self.had_off.discard(ch)
        self.doubts[ch].append(_Doubt(self.clock.now, self.clock.now, n, link, self.engine._job))

    # ---- requests --------------------------------------------------------------------------------------
    def _request(self, n: _Request, ask, *, off: tuple[str, ...] = (), by: str | None = None):
        """Ask the service for something, and wait until it has nothing more to do. Returns its answer, or its error.
        `off`: that these are to be off is part of it; `by`: the program whose own they are."""
        self._judge_answering()
        self.now = self.asked = n
        for ch in off:
            self.to_be_off.setdefault(ch, set()).add(by)
            self.off_sent.pop(ch, None)
            self.had_off.discard(ch)
            if ch in self.told_on and self.told_on.pop(ch) is None:
                n.left_on.add(ch)
            if ch in self.either:
                self.either.remove(ch)
                n.was_either.add(ch)
            if self.block is not None:
                if by == self.block.who or ch in self.block.switched_on:
                    self.block.put_off.add(ch)
                for its in (self.block.on_before, self.block.unsure, self.block.switched_on):
                    its.discard(ch)
        try:
            got = ask()
        except DsoError as exc:
            got = exc
        self._idle()
        if self.life.dead:
            self.now = _Request("")
            return DsoError("the service is dead")
        for ch in self.hidden:
            self.problems.append(f"{ch} was on again soon after its OFF, and one wrong reply in {n} was enough to hide it")
        self.hidden.clear()
        if isinstance(got, ApplyResult):
            self._judge_said(f"the answer to {n}", (got.output, *got.view.outputs))
        elif isinstance(got, EngineStatus):
            self._judge_said(f"the answer to {n}", got.outputs)
        self._judge_said(f"the view after {n}", self.engine.view().outputs, now=True)
        self.now = _Request("")
        return got

    def _judge_said(self, where: str, outputs, *, now: bool = False) -> None:
        """What is said of an output is what the instrument said last by then, and not a single reply that contradicts
        what was known; `now`: and nothing has gone out to it since."""
        for o in outputs:
            if o.state == "unknown":
                continue
            by_then = [(states[o.channel], true) for at, states, true in self.replies
                       if at <= o.evidence_at + 1e-9 and o.channel in states]
            if not by_then or by_then[-1][0] is not (o.state == "on"):
                self.problems.append(f"{where} says that {o.channel} is {o.state}, and the instrument did not")
            elif not by_then[-1][1] and (o.state == "on") not in [on for on, true in by_then if true][-1:]:
                self.problems.append(f"{where} says that {o.channel} is {o.state}, which one wrong reply said")
            elif now and o.evidence_at < self.switched_at.get(o.channel, 0) - 1e-9:
                self.problems.append(f"{where} says that {o.channel} is {o.state}, as it was before it was switched")

    def _judge_answering(self) -> None:
        """Between two requests: whoever was told that an output is on answers for it."""
        view = self.engine.view()
        for ch, who in self.told_on.items():
            if view.output(ch).responsible_session != who:
                self.problems.append(f"{who} does not answer for {ch} any more, which it was told is on: "
                                     f"{view.output(ch).responsible_session} does")

    def _answer(self, s: str, got) -> bool:
        """A program gets its answer, or never does: then that is its end. Whether it did."""
        at, self.answers = self.answers, self.answers + 1
        if at == self.lost_answer and not self.life.dead:
            self.end(s, clean=False)
            return False
        if isinstance(got, Exception) and self.stops:
            raise got
        return True

    def _told(self, s: str, n: _Request, on) -> None:
        for ch, _gen in on:
            if ch in self.blind:                # what it was told is that ON went out
                if not self.is_on(ch):
                    self.missed.add(ch)
                self.doubts[ch] = [d for d in self.doubts[ch] if d.request is not n]
            elif not self.is_on(ch):
                if self.went_off.get(ch, 0) <= n.true_at:
                    self.problems.append(f"told that {ch} is on, and it is off")
                continue
            self.told_on[ch] = s
            self.to_be_off.pop(ch, None)
            self.either.discard(ch)
            self._count_in_block(s, n, ch)
        if on:
            self.engine.acknowledge_on(s, on)

    def _count_in_block(self, s: str, n: _Request, ch: str) -> None:
        b = self.block
        if b is not None and n.what != "set":
            b.put_off.discard(ch)
        if b is not None and b.who == s and n.what != "set" and (ch not in b.on_before | b.unsure or ch in b.interrupted):
            b.switched_on.add(ch)

    def _is_lost(self) -> bool:
        return self.answers == self.lost_answer

    def _over(self, s: str) -> bool:
        return self.life.dead or s in self.gone

    def open(self, name: str, **kw) -> str:
        kw.setdefault("keep_outputs_on", self.keeps)
        s = self.engine.open_session(name, pid=1, **kw)
        self.keeping[s] = kw["keep_outputs_on"]
        return s

    def _apply(self, what: str, s: str, ch: str, wants: dict, kw: dict) -> None:
        if self._over(s):
            return
        e, ch = self.engine, LOAD_INPUT if self.load else ch
        n = _Request(what, s, ch, {ch: {k: (v,) for k, v in wants.items() if v is not None}}, "mode" in kw)
        got = self._request(n, lambda: e.apply_load(s, e.auth(s), **kw) if self.load else e.apply(s, e.auth(s), ch, **kw),
                            off=(ch,) if what == "off" else (), by=s)
        failed, lost = isinstance(got, Exception), self._is_lost()
        self._made(ch, {} if failed else {k: v for k, v in kw.items() if k in ("volts", "amps", "mode", "level")}, failed)
        if ch in self.told_on and (failed or lost) and (ch in n.sent_off or ch in n.sent_on) \
                or lost and not failed and what == "on" and self.told_on.get(ch, s) != s:
            del self.told_on[ch]                # it was switched off for this, or is another ON, or somebody else's now:
                                                # nobody was told of that
        if failed and ch in n.sent_off and self.block is not None:
            self.block.interrupted.add(ch)
        if not failed:
            for name in ("volts", "amps", "mode", "level"):
                if name in kw and self.settings(ch)[name] != kw[name]:
                    self.problems.append(f"{n} was done, and it has {self.settings(ch)}")
                said = getattr(got.output, {"volts": "v_set", "amps": "i_set"}.get(name, name))
                if name in kw and said != kw[name]:
                    self.problems.append(f"{n} was done, and the answer says that {name} is {said}")
            if what == "off" and got.output.state == "off" and self.is_on(ch) and self._came_on_at(ch) <= n.true_at:
                self.problems.append(f"told that {ch} is off, and it is on")
            said = got.output.state, got.output.needs_off   # (off, and not proven: then that OFF is owed)
            if what in ("on", "off") and said != ("unknown" if ch in self.blind else what, ch in self.blind and what == "off"
                                                  ) and (what == "on" or said != ("unknown", True)):
                self.problems.append(f"{n} was done, and the answer says that {ch} is {got.output.state}")
            if what == "on" and [c for c, _gen in got.on] != [ch]:
                self.problems.append(f"{n} was done, and the answer says that {got.on} is on")
            if not lost:
                self._told(s, n, got.on)
            elif got.on:
                self._count_in_block(s, n, ch)
        self._answer(s, got)

    def _made(self, ch: str, settings: dict, failed: bool) -> None:
        if failed or "mode" in settings and settings["mode"] != self.made[ch].get("mode"):
            self.made[ch].clear()
        self.made[ch].update(settings)

    def on(self, s: str, ch: str = "CH1", **kw) -> None:
        """Decided on what its program sees, where that says what the settings are (or on what it says it saw)."""
        if self._over(s):
            return
        seen = self.engine.view().output(LOAD_INPUT if self.load else ch)
        if self.load:
            wants = {"mode": kw.get("mode"), "level": kw.get("level")}
            if not wants["mode"] and seen.mode and seen.level is not None:
                kw = {"expected_mode": seen.mode, "expect_level": seen.level, **kw}
                wants = {"mode": kw["expected_mode"], "level": kw["expect_level"]}
        else:
            wants = {}
            for name, value in (("volts", seen.v_set), ("amps", seen.i_set)):
                if name not in kw and value is not None:
                    kw = {f"expect_{name}": value, **kw}
                wants[name] = kw.get(name, kw.get(f"expect_{name}"))
        self._apply("on", s, ch, wants, {"on": True, **kw})

    def set(self, s: str, ch: str = "CH1", **kw) -> None:
        self._apply("set", s, ch, {k: v for k, v in kw.items() if k != "renew"}, kw)

    def off(self, s: str, ch: str = "CH1", **kw) -> None:
        self._apply("off", s, ch, {}, {"on": False, **kw})

    def look(self, s: str) -> None:
        if not self._over(s):
            self._request(_Request("look", s), lambda: self.engine.status(s))

    def begin(self, s: str) -> str | None:
        if self._over(s):
            return None
        before, at = {ch: self.settings(ch) for ch in self.all}, len(self.sent)
        got = self._request(_Request("begin", s), lambda: self.engine.begin_preserve(s, self.engine.auth(s)))
        if not isinstance(got, Exception):
            on = {ch for ch in self.channels if self.is_on(ch) and ch not in self.to_be_off}
            unsure = on - set(self.told_on) | {ch for ch in self.channels if self.went_off.get(ch, 0) > at}
            # (one that cannot say whether it is on is never switched on again by a block, and goes off with it)
            self.block = _Block(s, got, on - unsure, unsure, {ch: {k: (before[ch][k], v) for k, v in
                                                                  self.settings(ch).items()} for ch in self.all})
        answered = self._answer(s, got)
        return got if answered and not isinstance(got, Exception) else None

    def finish(self, s: str, handle: str | None, *, normal: bool = True) -> None:
        if handle is None or self._over(s):
            return
        b = self.block
        n = _Request("finish", s, wants={ch: b.saved[ch] for ch in self.channels
                                         if normal and ch in b.on_before | b.unsure})
        for made in self.made.values():
            made.clear()
        got = self._request(n, lambda: self.engine.finish_preserve(s, handle, normal=normal))
        if self.life.dead:
            return self._answer(s, got) and None
        self.block = None
        failed, lost = isinstance(got, Exception) or bool(got.errors), self._is_lost()
        for ch in b.switched_on | b.unsure:     # it goes off with it, whatever becomes of the rest
            if self.told_on.get(ch) == s:
                del self.told_on[ch]
                if ch in b.unsure and ch not in b.switched_on and ch not in n.sent_off:
                    self.either.add(ch)
        errors, notes = ((), ()) if isinstance(got, Exception) else (got.errors, got.notes)
        for ch, who in list(self.told_on.items()):
            if ch in n.sent_off or who in (s, None) and any(line.startswith(ch) for line in errors):    # (or could not
                                                                                                # even be sent OFF)
                if not self.is_on(ch) and not isinstance(got, Exception) and not any(ch in line for line in
                                                                                     (*errors, *notes)):
                    self.problems.append(f"{ch} was left off, and that was not said in {got}")
                if failed or lost or not self.is_on(ch) or ch in self.blind or ch in self.came_on:
                    del self.told_on[ch]
        if not failed and normal:
            for ch in self.channels:
                wrong = {k: v for k, v in self.settings(ch).items() if v not in b.saved[ch][k]}
                if wrong:
                    self.problems.append(f"{ch} has {wrong} after a block that restored {b.saved[ch]}")
        if not isinstance(got, Exception) and not lost:
            self._told(s, n, got.on)
        self._answer(s, DsoError("; ".join(got.errors)) if failed and not isinstance(got, Exception) else got)

    def override(self, s: str) -> None:
        """Take over from whoever is in control."""
        view = self.engine.view()
        if self._over(s) or view.controller in (None, s):
            return
        its = tuple(o.channel for o in view.outputs if o.responsible_session == view.controller)
        got = self._request(_Request("override", s), lambda: self.engine.override(
            s, expected_controller=view.controller, expected_epoch=view.epoch), off=its)
        if not isinstance(got, Exception):
            self._results(got.results)

    def safe_state(self, s: str, *, rearms: bool = True) -> None:
        if self._over(s):
            return
        got = self._request(_Request("safe state", s), lambda: self.engine.safe_state(s), off=tuple(self.all))
        if isinstance(got, Exception):
            return
        self._results(got.results)
        for ch in self.blind:
            self.person(s, ch)
        if rearms and not self.life.dead:
            self._request(_Request("rearm", s), lambda: self.engine.rearm(s, got.revision))

    def person(self, s: str, ch: str) -> None:
        """Somebody looks at an output, and if it is off, says so."""
        if not self._over(s) and not self.is_on(ch):
            self._request(_Request("person", s), lambda: self.engine.acknowledge_off(s, ch))

    def _results(self, results) -> None:
        for r in results:
            if r.outcome == "confirmed" and self.is_on(r.channel) and self._came_on_at(r.channel) <= self.asked.true_at:
                self.problems.append(f"{r.channel} was confirmed off, and it is on")

    def _came_on_at(self, ch: str) -> float:
        """The exchange in which it last came on by itself (0: never)."""
        return self.came_on.get(ch, self.was_back.get(ch, 0))

    def end(self, s: str, *, clean: bool) -> None:
        if self._over(s):
            return
        self.gone.add(s)
        its = [ch for ch, who in self.told_on.items() if who == s]
        off = [ch for ch in its if not (clean or self.keeping[s])]
        for ch in [ch for ch in its if ch not in off]:
            if self.block is not None and self.block.who == s and ch in self.block.switched_on:
                off.append(ch)                  # in the middle of a block: what that switched on goes off
            elif self.block is not None and self.block.who == s and ch in self.block.unsure | self.block.put_off:
                self.either.add(ch)
                del self.told_on[ch]
            elif any(not d.unclear for d in self.doubts[ch]):
                off.append(ch)                  # an ON before may still land: it goes off at any end
            elif self.doubts[ch]:
                self.either.add(ch)
                del self.told_on[ch]
        got = self._request(_Request("end", s), lambda: self.engine.end_session(s, clean=clean), off=tuple(off))
        if self.life.dead:
            return
        if self.block is not None and self.block.who == s:
            self.block = None
        self.told_on = {ch: None if who == s else who for ch, who in self.told_on.items()}
        if isinstance(got, Exception):
            self.problems.append(f"an end raised {got!r}")
        else:
            self._results(got)

    def program(self, name: str, body) -> None:
        """A script: its block, and the end it comes to."""
        s = self.open(name)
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
            if not self.life.dead:
                self._judge_answering()
            self.quiet = True
            self.restart()
            self.now = _Request("in the end")
            observer = self.open("observer")
            self.clock.sleep(self.window + 0.1)
            for _ in range(2):
                view = self.engine.status(observer, measure=False)
                self._idle()
                if self.engine._retry_at is not None:       # (its clock is not this one: what is due by it comes now)
                    self.engine._submit(engine_module._Job(engine_module.OFF, "undelivered",
                                                           self.engine._run_undelivered)).result(60)
                    self._idle()
                    view = self.engine.view()
            self._judge_said("the last view", view.outputs, now=True)
            for ch in self.all:
                self._judge_end(ch, view.output(ch))
            if not self.engine._thread.is_alive():
                self.problems.append("the engine has stopped")
            return self.problems
        finally:
            self.engine.close()

    def _judge_end(self, ch: str, o) -> None:
        on = self.is_on(ch)
        has = self.settings(ch)
        if wrong := {k: v for k, v in self.made[ch].items() if has[k] != v}:
            self.problems.append(f"{ch} was said to have {wrong}, nobody asked for anything else, and it has {has}")
        if o.state != "unknown" and (o.state == "on") is not on:
            self.problems.append(f"in the end {ch} is {'on' if on else 'off'}, and it is said to be {o.state}")
        if ch in self.told_on:
            if not on and ch not in self.missed:
                self.problems.append(f"{ch} is off, though a program was told it is on and nobody asked for OFF")
            return
        if not on or ch in self.either:
            return
        if self.has_to_obey:
            self.problems.append(f"{ch} is on, and the instrument would have switched it off")
        if ch in self.has_to_go:
            self.problems.append(f"{ch} is on: it came on again after its OFF, that was seen, and it was left at that")
        elif ch in self.came_on:
            return                              # and nobody saw it in time (docs/known-issues.md, K23)
        if ch not in self.had_off:
            self.problems.append(f"{ch} is on, and its OFF never reached the instrument, which can be reached")
        if not (o.needs_off or o.contradicted):
            self.problems.append(f"{ch} is on, and nobody owes its OFF: {o}")
        elif not [r for r in self.record[0] if r["channel"] == ch]:
            self.problems.append(f"{ch} is on, and that is not on record")
