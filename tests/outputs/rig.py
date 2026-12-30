"""What the tests of the output engine share: an engine on a simulated instrument, in virtual time.

Races are reproduced deterministically: `sim.hook` runs on the engine's executor thread at an exact command, and from
there asks for a Safe State (or anything else) the way another client would."""
from __future__ import annotations

import threading
from contextlib import contextmanager

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import UncertainExecution, VerificationFailed
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

SUPPLY, LOAD = "siglent-spd3303x", "siglent-sdl1020x"
ON1, OFF1, ON2, OFF2, OFF3 = (f"OUTPut {what}" for what in ("CH1,ON", "CH1,OFF", "CH2,ON", "CH2,OFF", "CH3,OFF"))
STATE, VOLTS, AMPS = "SYSTem:STATus?", "CH1:VOLTage?", "CH1:CURRent?"
LOAD_ON, LOAD_OFF, LOAD_STATE = ":SOURce:INPut:STATe 1", ":SOURce:INPut:STATe 0", ":SOURce:INPut:STATe?"
WINDOW = 3.0                        # s: a command that was sent may still take effect (both profiles)
HOLDS = engine_module._OFF_HOLDS_S  # s: an output that comes on again after its OFF is switched off again
ENDS = [pytest.param(False, True, id="clean"), pytest.param(True, False, id="kept"),
        pytest.param(True, True, id="clean-kept")]       # keep_outputs_on, clean: the ends that leave things on


class Pause:
    """Called, it holds whoever calls it until `go` is set; the first time only."""

    def __init__(self) -> None:
        self.inside, self.go = threading.Event(), threading.Event()

    def __call__(self, *_args) -> None:
        if not self.inside.is_set():
            self.inside.set()
            self.go.wait(10)


class Clock:
    """Virtual time, shared by the engine and its link. `on_sleep` runs once per sleep (on that thread)."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.on_sleep = None
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        with self._lock:
            self.now += max(0.0, s)
        if self.on_sleep is not None:
            self.on_sleep(s)


class Raw:
    """The engine alone, and what it puts on record: nobody acknowledges an ON unless a test does."""

    engine_class = OutputEngine

    def __init__(self, model: str = SUPPLY, *, profile=None) -> None:
        self.profile = profile or REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        self.clock = Clock()
        self.records: list[list[dict]] = []         # what was put on record, the newest last
        self.latches: list[dict | None] = []
        self.engine = self._engine(self.engine_class, on_state=self.record)

    def _engine(self, cls, **kw) -> OutputEngine:
        return cls(compiled(self.profile), self.sim.connect, instrument_id="bench", clock=self.clock,
                   sleep=self.clock.sleep, **kw)

    def record(self, records: list[dict], latch: dict | None) -> None:
        self.records.append(records)
        self.latches.append(latch)

    # ---- a service that dies, and is started again ----
    def dies(self) -> dict:
        """What was on record then, for `restarted`."""
        e = self.engine
        left = {"inherited": e._obligations_locked(), "latch": e._latch_record_locked(),
                "expected_identity": e.link.bound_identity}
        e.close()
        return left

    @contextmanager
    def restarted(self, inherited: list[dict] | None = None, **kw):
        """The engine of a service that was started again, with what was on record."""
        engine = self._engine(OutputEngine, inherited=inherited, **kw)
        try:
            yield engine
        finally:
            engine.close()

    # ---- what programs ask for ----
    def session(self, name: str = "A", **kw) -> str:
        return self.engine.open_session(name, pid=1, **kw)

    def auth(self, session: str):
        return self.engine.auth(session)

    def apply(self, session: str, ch: str = "CH1", **kw):
        return self.engine.apply(session, self.auth(session), ch, **kw)

    def set_load(self, session: str, **kw):
        return self.engine.apply_load(session, self.auth(session), **kw)

    def on(self, session: str, ch: str = "CH1", **kw):
        return self.apply(session, ch, on=True, **kw)

    def off(self, session: str, ch: str = "CH1", **kw):
        return self.engine.apply(session, None, ch, on=False, **kw)

    def override(self, session: str, controller: str, **kw):
        return self.engine.override(session, expected_controller=controller,
                                    expected_epoch=self.engine.view().epoch, **kw)

    def off_fails(self, session: str, ignored: int = 2) -> None:
        """This program asks for OFF, and CH1 (or a load's input) does not obey, the first `ignored` times."""
        ch = "CH1" if "CH1" in self.engine.profile.outputs else LOAD_INPUT
        self.sim.ignore(self.engine.profile.switch_command(ch, False), ignored)
        out = caught(lambda: self.off(session) if ch == "CH1" else self.engine.apply_load(session, None, on=False))
        assert isinstance(out, VerificationFailed), out

    def told(self, session: str, result) -> None:
        self.engine.acknowledge_on(session, result.on)

    def times_out(self, session: str, **kw) -> None:
        """A change that is done, whose caller stops waiting just before that is decided."""
        e, inside, go, real = self.engine, threading.Event(), threading.Event(), self.engine._commit
        wait = e._wait

        def held(job, ch):
            inside.set()
            assert go.wait(5)
            return real(job, ch)

        def gives_up(future, timeout, **options):
            assert inside.wait(5)               # not by the clock: a busy machine may need long to get there
            return wait(future, 0.01, **options)
        e._commit, e._wait = held, gives_up
        try:
            out = caught(lambda: self.apply(session, timeout=5, **kw))
            assert inside.is_set() and isinstance(out, UncertainExecution), out
        finally:
            go.set()
            e._commit, e._wait = real, wait
        self.settle()

    def settle(self) -> None:
        """Whatever the engine still had to do has been done."""
        self.engine.status(self.session("observer"), measure=False)

    def generation(self, ch: str) -> int:
        return self.engine.view().output(ch).off_generation

    # ---- what the instrument got ----
    def writes(self, text: str) -> int:
        return sum(1 for e in self.sim.trace if e.kind == "recv" and e.detail == text)

    def once(self, actions: dict) -> None:
        """Run each `actions[cmd]()` once, on the executor thread, when `cmd` reaches the instrument."""
        pending = dict(actions)

        def hook(received: str, _conn) -> None:
            action = pending.pop(received, None)
            if action is not None:
                action()
        self.sim.hook = hook

    def at(self, cmd: str, action) -> None:
        self.once({cmd: action})

    def pause_at(self, cmd: str) -> tuple[threading.Event, threading.Event]:
        """Hold the executor the next time `cmd` reaches the instrument: (it is there, let it go on)."""
        pause = Pause()
        self.at(cmd, pause)
        return pause.inside, pause.go

    def around_last_check(self, *, before=None, after=None) -> None:
        """Run `before()` once, right before the last check of a write, or `after()` once, when that check has let the
        write through and it is not handed to the transport yet."""
        real, todo = self.engine._last_check, [before, after]

        def run(i: int) -> None:
            action, todo[i] = todo[i], None
            if action is not None:
                action()

        def last_check(job, what):
            check = real(job, what)

            def wrapped():
                run(0)
                release = check()
                run(1)
                return release
            return wrapped
        self.engine._last_check = last_check


class Receiving(OutputEngine):
    """The engine with its callers as its programs' own side, as `LocalBackend` and `OutputClient` are: what a call
    returns has been received, and the ONs it says are acknowledged. What is only submitted is not."""

    def _received(self, session: str, answer):
        if answer.on:
            self.acknowledge_on(session, answer.on)
        return answer

    def apply(self, session, *a, **kw):
        return self._received(session, super().apply(session, *a, **kw))

    def apply_load(self, session, *a, **kw):
        return self._received(session, super().apply_load(session, *a, **kw))


class Bench(Raw):
    """An engine whose programs acknowledge every ON that a call returns (`Raw` is the engine alone)."""

    engine_class = Receiving

    def session(self, name: str = "script", **kw) -> str:
        return super().session(name, **kw)


class Hold:
    """Hold the executor inside the next status read, until released."""

    def __init__(self, bench) -> None:
        self.bench = bench
        self.inside, self.gate = bench.pause_at(STATE)

    def __enter__(self):
        self.status = self.bench.engine.submit_status(self.bench.session("poll"))
        assert self.inside.wait(5)
        return self

    def __exit__(self, *exc):
        self.gate.set()
        self.status.result(10)


def rearmed(_records, latch) -> bool:
    return bool(latch) and latch.get("latched") is False


class Gate:
    """A disk on which the first write that `when(records, latch)` picks waits inside until `release`. That write then
    fails if `fails` is set, and every later one if `full` is."""

    def __init__(self, b, when) -> None:
        self.when, self.inside, self.release = when, threading.Event(), threading.Event()
        self.records: list[list[dict]] = []
        self.latches: list[dict | None] = []
        self.fails: Exception | None = None
        self.full: Exception | None = None
        b.engine._on_state = self

    def __call__(self, records, latch) -> None:
        if self.when(records, latch) and not self.inside.is_set():
            self.inside.set()
            self.release.wait(10)
            if self.fails is not None:
                raise self.fails
        elif self.full is not None:
            raise self.full
        self.records.append(records)
        self.latches.append(latch)

    def held(self, fn) -> "Gate":
        """`fn` on a thread of its own, up to that write."""
        self.thread, self.out = in_thread(fn)
        assert self.inside.wait(5)
        return self

    def let_go(self):
        """The write goes on: what `fn` returned or raised."""
        self.release.set()
        self.thread.join(5)
        return self.out[0]


def caught(fn):
    """What `fn` returns, or raises."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def in_thread(fn):
    """`fn` on a thread of its own: (the thread, a list for what it returns or raises)."""
    out: list = []
    t = threading.Thread(target=lambda: out.append(caught(fn)), daemon=True)
    t.start()
    return t, out


def asked(b, cmd: str, what) -> int:
    """How often `cmd` reached the instrument during `what()`."""
    before = b.writes(cmd)
    what()
    return b.writes(cmd) - before


def land_late(b, after: float, start: float | None = None) -> None:
    """Delayed commands take effect once `after` seconds have passed since `start` (by default since now)."""
    start = b.clock.now if start is None else start

    def maybe(_s):
        if b.clock.now - start >= after:
            b.clock.on_sleep = None
            b.sim.run_delayed()
    b.clock.on_sleep = maybe
