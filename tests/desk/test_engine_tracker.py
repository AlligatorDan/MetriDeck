"""The panel's "which engine am I looking at" (`EngineTracker`), explored exhaustively.

A small world: up to three runs of the service (A, then B, then C; an old one never comes back), each numbering
its views. Events, in any order: the live engine is replaced; an engine publishes a new view (an old one too: a
packet delayed on the way); a view published before arrives again; the panel's own look starts, takes its view
from the live engine, and ends well or fails (a look is one at a time). Every state reachable in `DEPTH` events
is checked:

* I1: what is shown and not stale is not contradicted by anything received since the last look started that the
  look did not settle; before any look, only one engine has published.
* I2: a click may decide only on the engine the last good look saw, with I1 holding.
* I3: a look that nothing arrived during shows its engine, not stale, and decisions may be taken on it.
* I4: a look during which another engine published something new leaves the panel stale and wanting a look.

The same exploration with the bugs of earlier rounds put back finds a violation (the exploration has teeth).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from metrideck.desk.engine_tracker import EngineTracker

ENGINES = ("A", "B", "C")
MAX_SEQ = 2
DEPTH = 12       # events: the longest sequence of an earlier finding (U8) takes 8


def _fz(d: dict) -> tuple:
    return tuple(sorted(d.items()))


@dataclass(frozen=True)
class _World:
    tracker: tuple              # the tracker's fields, frozen
    live: int = 0               # which engine the panel's own connection reaches
    seqs: tuple = (0, 0, 0)     # each engine's newest view number
    shown: tuple | None = None  # (engine, seq) the panel shows
    stale: bool = False
    phase: str = "idle"         # a look: idle, started, viewed
    covered: tuple = ()
    viewed: tuple | None = None
    # what the panel received: per engine the newest view number, in all, before the last good look started (base),
    # since then (since), and since the look under way started (during)
    received: tuple = ()
    base: tuple = ()
    since: tuple = ()
    during: tuple = ()
    start_received: tuple = ()
    looked_at: tuple = ()       # (the engines earlier good looks saw, the one the last saw)
    last_good_quiet: bool = False   # the last event was a good look that nothing arrived during


def _freeze(t: EngineTracker) -> tuple:
    own = None if t.own is None else (t.own.incarnation, t.own.seq)
    return (t.state, own, frozenset(t.retired), _fz(t.pending), _fz(t.settled), t.failed)


def _thaw(frozen: tuple, cls: type) -> EngineTracker:
    state, own, retired, pending, settled, failed = frozen
    return cls(state=state, own=None if own is None else SimpleNamespace(incarnation=own[0], seq=own[1]),
               retired=set(retired), pending=dict(pending), settled=dict(settled), failed=failed)


def _bump(frozen: tuple, engine: str, seq: int) -> tuple:
    d = dict(frozen)
    d[engine] = max(d.get(engine, -1), seq)
    return _fz(d)


def _saw(looked_at: tuple, engine: str) -> tuple:
    if not looked_at:
        return frozenset(), engine
    earlier, last = looked_at
    return (earlier | {last}) - {engine}, engine


def _receive(w: _World, t: EngineTracker, engine: str, seq: int) -> _World:
    verdict = t.published(engine, seq)
    shown, stale = w.shown, w.stale
    if verdict == "show" and (shown is None or shown[0] != engine or seq > shown[1]):
        shown, stale = (engine, seq), False
    elif verdict == "doubt":
        stale = True
    return replace(w, tracker=_freeze(t), shown=shown, stale=stale,
                   received=_bump(w.received, engine, seq), since=_bump(w.since, engine, seq),
                   during=_bump(w.during, engine, seq) if w.phase != "idle" else w.during)


def _successors(w: _World, cls: type):
    t = lambda: _thaw(w.tracker, cls)        # noqa: E731 - a fresh copy for each event
    w = replace(w, last_good_quiet=False)
    if w.live + 1 < len(ENGINES):
        yield "restart", replace(w, live=w.live + 1)
    for i in range(w.live + 1):
        if w.seqs[i] < MAX_SEQ:
            seqs = tuple(s + 1 if j == i else s for j, s in enumerate(w.seqs))
            yield f"publish {ENGINES[i]}{seqs[i]}", _receive(replace(w, seqs=seqs), t(), ENGINES[i], seqs[i])
        if w.seqs[i]:
            yield f"again {ENGINES[i]}{w.seqs[i]}", _receive(w, t(), ENGINES[i], w.seqs[i])
    if w.phase == "idle":
        tr = t()
        covered = tr.look_started()
        yield "look starts", replace(w, tracker=_freeze(tr), phase="started", covered=_fz(covered), during=(),
                                     start_received=w.received)
    if w.phase == "started" and w.seqs[w.live] < MAX_SEQ:
        seqs = tuple(s + 1 if j == w.live else s for j, s in enumerate(w.seqs))
        yield "look sees", replace(w, seqs=seqs, phase="viewed", viewed=(ENGINES[w.live], seqs[w.live]))
    if w.phase == "viewed":
        tr = t()
        engine, seq = w.viewed
        shown, stale = w.shown, w.stale
        if tr.looked(SimpleNamespace(incarnation=engine, seq=seq), dict(w.covered)):
            if shown is None or shown[0] != engine or seq > shown[1]:
                shown = (engine, seq)
            stale = False
        else:
            stale = True
        yield f"look ends well at {engine}{seq}", replace(
            w, tracker=_freeze(tr), shown=shown, stale=stale, phase="idle", covered=(), viewed=None,
            base=w.start_received, since=w.during, during=(), looked_at=_saw(w.looked_at, engine),
            last_good_quiet=not w.during)
    if w.phase != "idle":
        tr = t()
        tr.look_failed()
        yield "look fails", replace(w, tracker=_freeze(tr), stale=True, phase="idle", covered=(), viewed=None,
                                    during=())


def _violations(w: _World, cls: type) -> list[str]:
    tr = _thaw(w.tracker, cls)
    out = []
    retired, last = (set(w.looked_at[0]), w.looked_at[1]) if w.looked_at else (set(), None)
    received, since, base = dict(w.received), dict(w.since), dict(w.base)
    if w.shown is not None and not w.stale:
        engine = w.shown[0]
        if not w.looked_at:
            if set(received) - {engine}:
                out.append(f"I1: {engine} shown while {sorted(set(received) - {engine})} published, before any look")
        else:
            if engine != last:
                out.append(f"I1: {engine} shown, the last good look saw {last}")
            for other, seq in since.items():
                if other != engine and other not in retired and seq > base.get(other, -1):
                    out.append(f"I1: {engine} shown, {other}{seq} came since the last good look started")
    # the panel decides on what it shows, only if nothing is stale and the tracker lets it
    if w.shown is not None and not w.stale and tr.may_decide(w.shown[0]) and last != w.shown[0]:
        out.append(f"I2: a click may decide on {w.shown} (the last good look saw {last})")
    if w.last_good_quiet:
        engine = last
        if w.stale or w.shown is None or w.shown[0] != engine or not tr.may_decide(engine):
            out.append(f"I3: a look at {engine} that nothing came during left {w.shown} (stale {w.stale})")
    return out


def _explore(cls: type = EngineTracker, depth: int = DEPTH) -> tuple[int, list[tuple[list[str], list[str]]]]:
    """Breadth first, to `depth` events (each state once, at the fewest events that reach it)."""
    start = _World(tracker=_freeze(cls()))
    seen = {start}
    frontier: list[tuple[_World, list[str]]] = [(start, [])]
    found: list[tuple[list[str], list[str]]] = []
    for _ in range(depth):
        following = []
        for w, path in frontier:
            for label, nxt in _successors(w, cls):
                steps = [*path, label]
                bad = _violations(nxt, cls)
                if label.startswith("look ends well") and not nxt.last_good_quiet:
                    tr = _thaw(nxt.tracker, cls)
                    earlier, engine = nxt.looked_at
                    news = [f"{o}{s}" for o, s in dict(nxt.since).items()
                            if o != engine and o not in earlier and s > dict(nxt.base).get(o, -1)]
                    if news and not (nxt.stale and tr.wants_look()):
                        bad.append(f"I4: {', '.join(news)} came during the look, and the panel is settled")
                if bad:
                    found.append((steps, bad))
                    if len(found) >= 3:
                        return len(seen), found
                elif nxt not in seen:
                    seen.add(nxt)
                    following.append((nxt, steps))
        frontier = following
    return len(seen), found


def test_every_reachable_state_keeps_the_rules():
    states, found = _explore()
    assert not found, "\n".join(f"{' -> '.join(steps)}: {bad}" for steps, bad in found)
    assert states > 50_000          # it did explore


class _SettlesAtTheEnd(EngineTracker):
    """U8: the look settles whatever is pending when it ends, also what came after it started."""

    def looked(self, view, covered):
        return super().looked(view, {**dict(self.pending), **covered})


class _ShowsItsOwnDuringAConflict(EngineTracker):
    """U7: once verified, a view published by the engine it had verified is shown during a conflict too."""

    def published(self, incarnation, seq):
        if self.own is not None and incarnation == self.own.incarnation and incarnation not in self.retired:
            return "show"
        return super().published(incarnation, seq)


class _FailedLookSettles(EngineTracker):
    """S11: a look that failed settles what it was to settle."""

    def look_failed(self):
        super().look_failed()
        self.pending.clear()
        if self.state == "conflicting" and self.own is not None:
            self.state = "verified"


class _TakesTheSecondEngineBeforeALook(EngineTracker):
    """T7: before its own first look, a second engine's view is shown."""

    def published(self, incarnation, seq):
        verdict = super().published(incarnation, seq)
        return "show" if self.own is None else verdict


@pytest.mark.parametrize("mutant", [_SettlesAtTheEnd, _ShowsItsOwnDuringAConflict, _FailedLookSettles,
                                    _TakesTheSecondEngineBeforeALook])
def test_the_exploration_finds_each_earlier_bug(mutant):
    _states, found = _explore(mutant)
    assert found, f"{mutant.__name__}: no violation found"


def test_a_look_that_started_before_a_new_engine_published_does_not_settle_it():
    """U8, as one sequence: A and B conflict, the look sees B, C publishes before the look is settled."""
    t = EngineTracker()
    assert t.published("A", 1) == "show"
    assert t.published("B", 1) == "doubt"
    covered = t.look_started()
    assert t.published("C", 1) == "doubt"
    assert not t.looked(SimpleNamespace(incarnation="B", seq=2), covered)
    assert t.state == "conflicting" and t.wants_look() and not t.may_decide("B")
    covered = t.look_started()
    assert t.looked(SimpleNamespace(incarnation="C", seq=2), covered)
    assert t.state == "verified" and t.retired == {"B"} and t.may_decide("C")


def test_during_a_conflict_nothing_published_is_shown_until_a_look():
    """U7: verified at A; C publishes; A's late views are not shown, also after a failed look."""
    t = EngineTracker()
    t.looked(SimpleNamespace(incarnation="A", seq=1), t.look_started())
    assert t.published("A", 2) == "show"
    assert t.published("C", 1) == "doubt"
    assert t.published("A", 3) == "ignore"
    t.look_started()
    t.look_failed()
    assert t.published("A", 4) == "ignore"
    assert not t.wants_look() and not t.may_decide("A")
    assert t.published("C", 1) == "doubt"     # the same view of C again makes it look again
