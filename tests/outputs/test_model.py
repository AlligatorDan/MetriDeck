"""A bounded, exhaustive model of the switching rules in docs/design/output-safety-plan.md.

It checks the rules, not the code: no Qt, sockets or drivers. Two sessions decide to switch one output ON while
Safe States come and go, the link may drop with an ON on the wire, and a single executor runs one job at a
time. Breadth-first search visits every reachable state; each invariant must hold in all of them.

Each rule is also switched off in turn, and the search must then find a counterexample: the model is only
worth something if it can tell the rules apart from weaker ones.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

import pytest

SESSIONS = ("A", "B")


@dataclass(frozen=True)
class Rules:
    auth_at_decision: bool = True       # False: the token is fetched when the request is admitted
    recheck_at_reserve: bool = True     # the executor checks the token again just before the write
    wait_for_late_on: bool = True       # Safe State does not confirm while an ON on a dropped link may still land
    latch: bool = True                  # after a Safe State nothing is admitted until a deliberate rearm
    rearm_bumps_epoch: bool = True      # a rearm invalidates what was decided while latched


@dataclass(frozen=True)
class On:
    session: str
    auth: int | None                    # the epoch it was authorized at; None: not yet taken
    born: int                           # Safe States admitted when it was decided
    latched: bool                       # it was decided while the latch was closed
    stage: str = "queued"               # queued, reserved, sent


@dataclass(frozen=True)
class S:
    epoch: int = 0
    pending: int = 0
    latched: bool = False
    controller: str | None = None
    phys_on: bool = False
    admitted: int = 0                   # Safe States admitted so far
    completed: int = 0                  # ... and completed (in order: one executor)
    shown: tuple[int, ...] = (0, 0)     # the epoch each session last saw
    seen_rev: tuple[int, ...] = (0, 0)  # the completed Safe State each session has received
    receipt: tuple[int | None, ...] = (None, None)
    decision: tuple[On | None, ...] = (None, None)
    queue: tuple = ()                   # On jobs and ("stop", session) jobs, urgent ones first
    current: object = None
    inflight: On | None = None          # an ON on a dropped link that may still take effect
    decisions_left: int = 2
    stops_left: int = 2
    drops_left: int = 1


def _set(t: tuple, i: int, v) -> tuple:
    return t[:i] + (v,) + t[i + 1:]


def _valid(s: S, who: str, auth: int | None, r: Rules) -> bool:
    return (auth == s.epoch and s.pending == 0 and not (r.latch and s.latched)
            and s.controller in (None, who))


def _apply_on(s: S, on: On, violations: list[str], *, late: bool = False) -> S:
    if s.completed > on.born:
        violations.append("I2: a Safe State reported OFF while an earlier ON could still take effect" if late
                          else "I1: an ON decided before a completed Safe State took effect after it")
    if on.latched:
        violations.append("latch: an ON decided while latched took effect after the rearm")
    return replace(s, phys_on=True)


def successors(s: S, r: Rules) -> list[tuple[str, S, list[str]]]:
    out: list[tuple[str, S, list[str]]] = []

    def add(name: str, nxt: S, bad: list[str] | None = None) -> None:
        out.append((name, nxt, bad or []))

    for i, who in enumerate(SESSIONS):
        add(f"observe {who}", replace(s, shown=_set(s.shown, i, s.epoch)))
        if s.decision[i] is None and s.decisions_left:
            on = On(who, s.shown[i] if r.auth_at_decision else None, s.admitted, s.latched)
            add(f"decide {who}", replace(s, decision=_set(s.decision, i, on), decisions_left=s.decisions_left - 1))
        on = s.decision[i]
        if on is not None:
            if on.auth is None:
                on = replace(on, auth=s.epoch)
            nxt = replace(s, decision=_set(s.decision, i, None))
            if _valid(s, who, on.auth, r):
                add(f"submit {who}", replace(nxt, controller=who, queue=nxt.queue + (on,)))
            else:
                add(f"refused {who}", nxt)
        if s.stops_left:
            add(f"safe state {who}", replace(
                s, epoch=s.epoch + 1, pending=s.pending + 1, controller=None, admitted=s.admitted + 1,
                stops_left=s.stops_left - 1, queue=(("stop", who),) + s.queue))
        if s.receipt[i] is not None:
            add(f"receive {who}", replace(s, seen_rev=_set(s.seen_rev, i, s.receipt[i]),
                                          receipt=_set(s.receipt, i, None), shown=_set(s.shown, i, s.epoch)))
        if s.latched and s.pending == 0 and s.seen_rev[i] == s.completed:
            epoch = s.epoch + 1 if r.rearm_bumps_epoch else s.epoch
            add(f"rearm {who}", replace(s, latched=False, epoch=epoch, shown=_set(s.shown, i, epoch)))

    if s.current is None and s.queue:
        stops = [j for j in s.queue if not isinstance(j, On)]
        job = stops[0] if stops else s.queue[0]
        rest = list(s.queue)
        rest.remove(job)
        add("start", replace(s, current=job, queue=tuple(rest)))

    job = s.current
    if isinstance(job, On):
        if job.stage == "queued":
            if not r.recheck_at_reserve or _valid(s, job.session, job.auth, r):
                add("reserve", replace(s, current=replace(job, stage="reserved")))
            else:
                add("abort at reserve", replace(s, current=None))
        elif job.stage == "reserved":
            add("send", replace(s, current=replace(job, stage="sent")))
        elif job.stage == "sent":
            bad: list[str] = []
            nxt = _apply_on(s, job, bad)
            add("applied", replace(nxt, current=None), bad)
            if s.drops_left:
                add("link drops", replace(s, current=None, inflight=job, drops_left=s.drops_left - 1))
    elif job is not None:
        _, who = job
        if not (r.wait_for_late_on and s.inflight is not None):
            i = SESSIONS.index(who)
            add("stop done", replace(s, current=None, phys_on=False, pending=s.pending - 1, latched=True,
                                     completed=s.completed + 1, epoch=s.epoch + 1,
                                     receipt=_set(s.receipt, i, s.completed + 1)))

    if s.inflight is not None:
        bad = []
        nxt = _apply_on(s, s.inflight, bad, late=True)
        add("late ON lands", replace(nxt, inflight=None), bad)
        add("late window ends", replace(s, inflight=None))
    return out


def explore(r: Rules) -> tuple[int, list[str] | None]:
    """States visited, and the shortest path to a violation (None if there is none)."""
    start = S()
    seen = {start: None}
    todo = deque([start])
    while todo:
        s = todo.popleft()
        for name, nxt, bad in successors(s, r):
            if bad:
                path, back = [f"{name}: {bad[0]}"], s
                while seen[back] is not None:
                    back, step = seen[back]
                    path.append(step)
                return len(seen), path[::-1]
            if nxt not in seen:
                seen[nxt] = (s, name)
                todo.append(nxt)
    return len(seen), None


def test_the_rules_hold_in_every_reachable_state():
    states, counterexample = explore(Rules())
    assert counterexample is None, " -> ".join(counterexample)
    assert states > 1000                # it did explore


@pytest.mark.parametrize("weaker, finds", [
    (Rules(auth_at_decision=False), "I1"),
    (Rules(recheck_at_reserve=False), "I1"),
    (Rules(wait_for_late_on=False), "I2"),
    (Rules(rearm_bumps_epoch=False), "latch"),
])
def test_each_rule_is_needed(weaker, finds):
    _states, counterexample = explore(weaker)
    assert counterexample is not None, f"{weaker} found nothing"
    assert counterexample[-1].split(": ", 1)[1].startswith(finds), counterexample
