"""Random histories of operations and faults against the engine, checked against the simulator's own physical
record (never the engine's). The races are in test_engine.py; here every step is sequential."""
from __future__ import annotations

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from metrideck.errors import DsoError
from metrideck.outputs.profile import validate_results

from .test_engine import Bench

CHANNELS = ("CH1", "CH2", "CH3")
NAMES = ("A", "B")


class EngineMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.b = Bench()
        self.sessions = {name: self.b.session(name) for name in NAMES}
        self.keeps = {name: False for name in NAMES}       # each session's own wish to keep its outputs on
        self.old_auths: list = []
        self.latched_from: int | None = None    # trace position where the latch closed (a Safe State asked for)
        self.leave_ok: set[str] = set()         # outputs left on on purpose, or switched on at the front
        self.revision = 0

    def teardown(self) -> None:
        self.b.engine.close()

    def _try(self, fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except (DsoError, ValueError):
            return None

    def _mark(self) -> int:
        return len(self.b.sim.trace)

    # ---- operations ---------------------------------------------------------------------------------
    @rule(who=st.sampled_from(NAMES), ch=st.sampled_from(CHANNELS))
    def switch_on(self, who, ch):
        s = self.sessions[who]
        self._try(self.b.engine.apply, s, self.b.auth(s), ch, on=True)

    @rule(who=st.sampled_from(NAMES), ch=st.sampled_from(CHANNELS))
    def switch_off(self, who, ch):
        s = self.sessions[who]
        self._try(self.b.engine.apply, s, self.b.auth(s), ch, on=False)

    @rule(who=st.sampled_from(NAMES), ch=st.sampled_from(("CH1", "CH2")),
          volts=st.floats(0, 32), amps=st.floats(0, 3.2))
    def change(self, who, ch, volts, amps):
        s = self.sessions[who]
        self._try(self.b.engine.apply, s, self.b.auth(s), ch, volts=round(volts, 2), amps=round(amps, 2))

    @rule(who=st.sampled_from(NAMES))
    def decide_now_use_later(self, who):
        self.old_auths.append((self.sessions[who], self.b.auth(self.sessions[who])))

    @rule(ch=st.sampled_from(CHANNELS))
    def use_an_old_decision(self, ch):
        if self.old_auths:
            session, auth = self.old_auths.pop(0)
            if session in self.sessions.values():
                self._try(self.b.engine.apply, session, auth, ch, on=True)

    @rule(who=st.sampled_from(NAMES))
    def safe_state(self, who):
        if self.latched_from is None:
            self.latched_from = self._mark()
        stop = self.b.engine.safe_state(self.sessions[who])
        validate_results(stop.results, CHANNELS)
        self.revision = stop.revision
        for r in stop.results:
            if r.outcome == "confirmed":
                self.leave_ok.discard(r.channel)

    @rule(who=st.sampled_from(NAMES))
    def rearm(self, who):
        if self._try(self.b.engine.rearm, self.sessions[who], self.revision) is not None:
            self.latched_from = None

    @rule(who=st.sampled_from(NAMES), clean=st.booleans(), keep=st.booleans())
    def end_and_reopen(self, who, clean, keep):
        s = self.sessions[who]
        view = self.b.engine.view()
        if clean or self.keeps[who]:
            self.leave_ok |= {o.channel for o in view.outputs if o.responsible == who and not o.needs_off}
        self.b.engine.end_session(s, clean=clean)
        self.sessions[who] = self.b.session(who, keep_outputs_on=keep)
        self.keeps[who] = keep

    @rule(who=st.sampled_from(NAMES))
    def begin_block(self, who):
        handle = self._try(self.b.engine.begin_preserve, self.sessions[who], self.b.auth(self.sessions[who]))
        if handle is not None:
            self.handles = getattr(self, "handles", {})
            self.handles[who] = (self.sessions[who], handle)

    @rule(who=st.sampled_from(NAMES), normal=st.booleans())
    def end_block(self, who, normal):
        session, handle = getattr(self, "handles", {}).pop(who, (None, None))
        if handle is not None and session == self.sessions[who]:
            self._try(self.b.engine.finish_preserve, session, handle, normal=normal)

    @rule(who=st.sampled_from(NAMES))
    def status(self, who):
        self.b.engine.status(self.sessions[who])

    # ---- faults ---------------------------------------------------------------------------------------
    @rule(ch=st.sampled_from(CHANNELS), on=st.booleans())
    def ignore_next_switch(self, ch, on):
        self.b.sim.ignore(f"OUTPut {ch},{'ON' if on else 'OFF'}")

    @rule(ch=st.sampled_from(("CH1", "CH2")))
    def lose_next_on_on_the_wire(self, ch):
        cmd = f"OUTPut {ch},ON"
        self.b.sim.delay(cmd)
        self.b.sim.fail(cmd, when="after", exc=DsoError("connection reset"))

    @rule(who=st.sampled_from(NAMES), ch=st.sampled_from(("CH1", "CH2")))
    def switch_on_and_lose_it_on_the_wire(self, who, ch):
        self.lose_next_on_on_the_wire(ch)
        self.switch_on(who, ch)

    @rule()
    def late_commands_land(self):
        """Only while the engine still says an ON may land: that is the assumption it works on."""
        view = self.b.engine.view()
        delayed = {cmd.split()[1].split(",")[0] for _conn, cmd in self.b.sim._delayed}
        if delayed and all(view.output(ch).uncertain for ch in delayed):
            self.b.sim.run_delayed()

    @rule()
    def late_window_passes(self):
        self.b.clock.now += 10.0
        self.b.sim._delayed.clear()             # what had not landed by now never will

    @rule(query=st.sampled_from(("SYSTem:STATus?", "CH1:VOLTage?")))
    def garble_a_reply(self, query):
        self.b.sim.reply(query, "ERR -113")

    @rule(ch=st.sampled_from(CHANNELS), on=st.booleans())
    def front_panel(self, ch, on):
        self.b.sim.press(ch, on)
        if on:
            self.leave_ok.add(ch)

    # ---- invariants -------------------------------------------------------------------------------------
    @invariant()
    def nothing_is_switched_on_while_latched(self):
        if self.latched_from is None:
            return
        sent = [e for e in self.b.sim.trace[self.latched_from:] if e.kind == "recv" and e.detail.endswith(",ON")]
        assert not sent, f"ON sent while latched: {sent}"

    @invariant()
    def off_is_never_claimed_for_an_output_that_is_on(self):
        view = self.b.engine.view()
        for o in view.outputs:
            if o.state == "off" and self.b.sim.is_on(o.channel):
                assert o.channel in self.leave_ok and self._pressed_since(o), \
                    f"{o.channel} reported OFF while it is on"

    def _pressed_since(self, o) -> bool:
        return any(e.kind == "front" and e.channel == o.channel for e in self.b.sim.trace)

    @invariant()
    def every_live_output_has_somebody_answering_for_it(self):
        view = self.b.engine.view()
        for ch in CHANNELS:
            if self.b.sim.is_on(ch) and ch not in self.leave_ok:
                assert view.output(ch).responsible is not None, f"{ch} is on and nobody answers for it"


EngineMachine.TestCase.settings = settings(max_examples=300, stateful_step_count=40, deadline=None,
                                           suppress_health_check=[HealthCheck.too_slow])
TestEngineMachine = EngineMachine.TestCase
