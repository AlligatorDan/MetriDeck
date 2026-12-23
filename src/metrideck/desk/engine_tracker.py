"""Which run of the service a supply or load panel is talking to, and so what it may show and decide on.

No Qt here: the panel calls it under its `_adopt_lock`, and `tests/desk/test_engine_tracker.py` explores it
exhaustively.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Verdict = Literal["show", "ignore", "doubt"]


@dataclass
class EngineTracker:
    """The service publishes views of its engine, and the panel also looks itself, on its own connection. After the
    service has started again, views of the old run and of the new one can arrive in any order, and nothing in
    them says which run is the newer one. So the panel is in one of three states:

    * ``unverified``: no look of its own has ended well yet. Views of one engine are shown; once a second engine
      has published, none is shown until a look. The first look settles those that had come when it started.
    * ``verified``: its own last look was at ``own``, and no other engine has published since that a look has
      not settled. Views ``own`` publishes are shown.
    * ``conflicting``: another engine has published since. Nothing published is shown, and what is shown stays
      stale, until a look that started after those views ends well. A look settles only the views that had come
      when it started (``look_started`` returns them); one that came later keeps the conflict, and the panel
      looks again (``wants_look``). A look that fails settles nothing.

    An engine a look of its own has moved on from (``retired``) is history: nothing it says is taken.
    """

    state: Literal["unverified", "verified", "conflicting"] = "unverified"
    own: Any = None                     # the view of the panel's own newest look (`EngineStatus`)
    retired: set[str] = field(default_factory=set)
    pending: dict[str, int] = field(default_factory=dict)   # engine -> its newest view that a look is to settle
    settled: dict[str, int] = field(default_factory=dict)   # engine -> its newest view a look has settled
    looking: bool = False               # (GUI thread) a look the panel started for a conflict is under way
    failed: bool = False                # the last look failed

    def published(self, incarnation: str, seq: int) -> Verdict:
        """A view the service published. ``show``: the panel shows it if it is newer than what it shows of that
        engine; ``ignore``; ``doubt``: what is shown may be anything now (stale), and a look is wanted."""
        if incarnation in self.retired:
            return "ignore"
        if self.own is not None and incarnation == self.own.incarnation:
            return "show" if self.state == "verified" else "ignore"
        if seq <= self.settled.get(incarnation, -1):
            return "ignore"             # a look since it has settled it
        self._doubt(incarnation, seq)   # (before any look: every view, to be settled by the first one)
        if self.state == "unverified" and len(self.pending) == 1:
            return "show"               # one engine so far
        self.state = "conflicting"
        return "doubt"

    def _doubt(self, incarnation: str, seq: int) -> None:
        self.pending[incarnation] = max(self.pending.get(incarnation, -1), seq)

    def look_started(self) -> dict[str, int]:
        """Right before a look of its own asks the engine: what it is to settle if it ends well."""
        return dict(self.pending)

    def looked(self, view: Any, covered: dict[str, int]) -> bool:
        """A look of its own ended well with `view`, having started when `covered` had come. True: the panel shows
        it (if it is newer than what it shows of that engine). False: what the panel shows is stale (another
        engine published after this look started), and it looks again (`wants_look`)."""
        self.failed = False
        for incarnation, seq in covered.items():
            self.settled[incarnation] = max(self.settled.get(incarnation, -1), seq)
            if self.pending.get(incarnation, -1) <= seq:
                self.pending.pop(incarnation, None)
        if view.incarnation in self.retired:
            return False
        if self.own is not None and self.own.incarnation != view.incarnation:
            self.retired.add(self.own.incarnation)
        if self.own is None or self.own.incarnation != view.incarnation or view.seq > self.own.seq:
            self.own = view
        for incarnation in (view.incarnation, *self.retired):
            self.pending.pop(incarnation, None)
        if self.pending:                # another engine published after this look started
            self.state = "conflicting"
            return False
        self.state = "verified"
        return True

    def look_failed(self) -> None:
        """A look of its own failed: it settles nothing."""
        self.failed = True

    def wants_look(self) -> bool:
        """A conflict that no look has settled, and the last look did not fail (else the next view published, or
        the next click, looks again)."""
        return self.state == "conflicting" and bool(self.pending) and not self.failed

    def may_decide(self, incarnation: str) -> bool:
        """May a click decide on a view of `incarnation`? Only on the engine its own last good look saw, with
        nothing published since by another engine that is unsettled (and, the panel's part, with nothing stale)."""
        return self.state == "verified" and self.own is not None and self.own.incarnation == incarnation
