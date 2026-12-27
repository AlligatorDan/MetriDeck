"""Is every output still as it was set? And if nobody can say so any more: start again from safe.

`IoController` uses what is here; `Talk` knows what the board has said. The rules:

* One reply may be wrong, two in a row are not (`_compare`).
* After an interruption, however short, everything is looked at once (`_look_whether_all_is_as_it_was`).
* No answer for `timeout_s`: contact is lost (`_check_contact_locked`).
* Something is on, and the board has confirmed no sign of life for `timeout_s`, although it answers everything else: its timer
  may not run, so nothing may stay on (`_check_its_timer_locked`).
* An output that nobody is sure of, for whatever reason: everything is made safe, and if that does not work from here, the
  timer of the firmware is left to run out (`_look_who_is_unsure_locked`)."""
from __future__ import annotations

import time
from collections.abc import Callable, Collection

from ..errors import ExchangeFailed
from .access import Access
from .journal import hms
from .output import OutputState
from .talk import Talk
from .types import Module

_NEVER = float("-inf")


class Watch(Talk):
    _access: Access
    _from_safe = False          # everything has been `owed` at once: when nothing is any more, the board is in order
    _only_looks = False         # `check_timer`: nothing is changed until everything has been read

    # ---- what the controller does --------------------------------------------------------------------------------
    def _make_safe_by_itself(self, outs: Collection[OutputState]) -> None:
        raise NotImplementedError

    def _make_owed_safe(self) -> None:
        raise NotImplementedError

    def _close_locked(self) -> None:
        """Nobody needs the connection any more: `_disconnect` follows."""
        self._contact.closed()
        self._looked_after = self._from_safe = False
        self._forget_the_outputs()

    def close_the_port(self, check: Callable[[], None], then: Callable[[], None]) -> None:
        """At once. `check` raises if something speaks against it: then nothing has changed. `then` does what goes with it. Both
        with the lock held."""
        with self._lock:
            self._check_open()
            check()
            self._leaving, link = True, self._link
        if link is not None:
            link.give_up()                      # (it may be asked who it is just now, in vain)

        def work() -> None:
            with self._lock:                    # (somebody may have opened it meanwhile)
                check()
                then()
                self._close_locked()
            self._disconnect()
        try:
            self._worker.call(work)
        finally:
            self._leaving = False

    # ---- contact, and the one rule -------------------------------------------------------------------------------
    def _check_contact_locked(self) -> None:
        """No answer for `timeout_s`: contact is lost, whoever notices it first."""
        if self._silence:
            return
        if self._contact.overdue() and self._contact.up and not self._can_be_asked:
            self._contact.answered()                    # nobody can tell
        self._check_its_timer_locked()
        if not self._contact.overdue() and not self._look_who_is_unsure_locked():
            return
        self._doubt_what_nobody_has_heard_locked()
        self._from_safe = self._held_locked()
        for out in self._outs.values() if self._from_safe else ():
            out.owed, out.let_go = True, True
        at = hms(self._contact.time_of_day(self._contact.good_at or 0.0))
        self._access.end_control(f"contact with the board was lost at {at}")
        self._looked_after = False
        self._forget_the_outputs()
        self._contact.lose(self._needed_locked())

    def _check_its_timer_locked(self) -> None:
        """What is on must go off by itself if this PC fails. A board that has started that timer, and does not any more, has
        been told otherwise by a typed line, or is broken."""
        timeout = self._contact.timeout
        if self._signals and self._looked_after and self._contact.in_order and not self._only_looks \
                and self._contact.unconfirmed_for >= timeout and not self._contact.overdue() \
                and any(out.held and not out.owed for out in self._outs.values()):
            self._start_from_safe_locked(f"the board has not confirmed a sign of life for {timeout:g} s, so its timer may not run")

    def _look_who_is_unsure_locked(self) -> bool:
        """The rule for whatever may go wrong with an output that was moved away from its safe value. If nobody has been
        sure of it for `timeout_s` (after an interruption: and for as long as it takes to read everything), everything is
        made safe. If it has not become safe after one more round, that cannot be done from here: nothing keeps the timer of
        its firmware going any more, once, until it has run out. (After a restart of the service nobody knows for how long that
        has been so: then `timeout_s` has to do.) True if contact has to be given up for that."""
        now, timeout, give_up = self._clock(), self._contact.timeout, False
        for out in self._outs.values() if self._link is not None and not self._only_looks else ():
            module = self._board.module(out.name)
            if out.held and out.away_since is None:
                out.away_since = self._old_since(out.reading)       # (something else has taken up all the time)
            if not out.held or self._contact.in_order and out.sure(module):
                out.unsure_since, out.let_go, out.found_on = None, False, False
                continue
            since = [out.unread_since, out.away_since]
            if out.unsure_since is None:
                since += [module.reached if module.misses and module.one_of_several else None,
                          None if self._contact.in_order else self._contact.good_at]
            if out.unsure_since is None or self._contact.in_order and not (out.owed or out.differs or module.misses):
                known = [at for at in since if at is not None]      # (what was before it was set is no doubt about it, unless
                began = min(now, max(out.moves_until, min(known))) if known else now    # nobody has been sure of it since)
                out.unsure_since = began if out.unsure_since is None else min(out.unsure_since, began)
            unsure_for, waits = now - out.unsure_since, self._stale_s if out.name in self._board.printed else timeout
            at_most = self._unsure_at_most(out, module)
            if not out.owed and unsure_for >= (waits if out.differs or module.misses or out.unread_since is not None else at_most):
                self._start_from_safe_locked(self._why_unsure(out, module))
            if unsure_for < at_most or out.let_go or self._contact.last_good is None:
                continue
            self._start_from_safe_locked(f"the output {out.name} is not confirmed at {out.safe}")
            for each in self._outs.values():
                each.let_go = each.let_go or each.held and self._board.module(each.name) is module
            if not self.profile.goes_safe_by_itself:
                continue
            if self._signals:
                self._looked_after = False              # (no sign of life before everything is safe)
            elif module.one_of_several:
                module.leave_alone(self._contact.long_enough)
            else:
                give_up = True
        return give_up

    def _unsure_at_most(self, out: OutputState, module: Module) -> float:
        """Seconds until the timer of its firmware is no longer fed."""
        timeout = self._contact.timeout
        waits = self._stale_s if out.name in self._board.printed else timeout
        return timeout if out.found_on else max(timeout, waits) + (0.0 if module.misses else self._a_round_s)

    def _patience(self) -> float:
        """Asking who it is feeds its timer, too: not for longer than that. (Once contact is lost, it has been left to run
        out.)"""
        with self._lock:
            patience, feeds = super()._patience(), self.profile.keepalive == "any" and self._contact.last_good is not None
            for out in self._outs.values() if feeds else ():
                if out.held and not out.let_go and out.unsure_since is not None:
                    at_most = self._unsure_at_most(out, self._board.module(out.name))
                    patience = min(patience, out.unsure_since + at_most - self._clock())
            return patience

    def _why_unsure(self, out: OutputState, module: Module) -> str:
        if module.misses and module.one_of_several:
            since = self._since(module)
            return f"the output {out.name} is out of reach: {since[0].lower()}{since[1:]}"
        if out.differs:
            return f"the output {out.name} reads {out.says()}" + (
                "" if out.expected is None else f" although it was set to {out.with_unit(out.expected)}")
        return f"the output {out.name} cannot be read any more" if out.unread_since is not None else \
            f"after an interruption nobody knows whether {_as_it_was(out)}"

    def _since(self, module: Module) -> str:
        return f"The module with device id {module.device} does not answer since " \
               f"{hms(self._contact.time_of_day(module.reached or 0.0))}"

    def _start_from_safe_locked(self, why: str) -> None:
        self._errors.add("", "", why)
        self._access.end_control(f"{why}, so everything is made safe ({hms(time.time())})")
        for out in self._outs.values():
            out.owed = True
        self._from_safe, self._safe_again_at = True, _NEVER

    # ---- is it still as it was set? --------------------------------------------------------------------------------
    def _upset(self, why: str) -> bool:
        """Something is not as it was set, and nobody knows what else is not: start again from safe."""
        with self._lock:
            self._start_from_safe_locked(why)
        self._make_safe_by_itself(self._outs.values())
        return True

    def _compare(self) -> bool:
        """Is every output still as it was set? One reply may be wrong, two in a row are not. True if not, and everything
        has been made safe because of that."""
        for out in self._outs.values() if self._looked_after else ():
            if not out.spec.readback or out.owed:
                continue
            if out.differs == 1:
                if out.name not in self._board.printed:         # (else the next line will say it)
                    self._next_poll = self._clock()
            elif out.differs and not out.held:                  # it was safe, and is not any more
                with self._lock:
                    out.owed, out.held, self._safe_again_at = True, True, _NEVER
                    out.returned.append(self._clock())
                    self._does_not_stay(out)
            elif out.differs:
                return self._upset(self._why_unsure(out, self._board.module(out.name)))
            elif out.is_safe_by_hand:
                self._make_safe_by_itself([out])
            elif out.is_new and out.name not in self._board.printed and not self._board.module(out.name).silent:
                if self._clock() < out.moves_until:
                    self._next_poll = min(self._next_poll, out.moves_until)
                elif out.expected is not None and not out.silent and out.unread_since is None:
                    self._next_poll = min(self._next_poll, self._clock())
                else:
                    self._next_poll = min(self._next_poll, self._clock() + self._contact.timeout / 4)
        return False

    def _does_not_stay(self, out: OutputState) -> None:
        out.does_not_stay()
        self._errors.add(out.name, f"{out.name} = {out.safe}", f"{out.name} {out.trouble}")

    def _look_whether_all_is_as_it_was(self) -> None:
        """After an interruption, however short: the board may have restarted. Unless every output says that it still is as
        it was set, everything is made safe."""
        if blind := [_as_it_was(o) for o in self._outs.values() if o.held and not o.owed and not o.spec.readback]:
            self._upset(f"after an interruption nobody knows whether {' and '.join(blind)}")
            return
        unclear = {o.name for o in self._outs.values() if o.spec.readback}
        until, tries = self._clock() + self._stale_s, 0
        while unclear and tries < 4 + len(self._outs) and self._clock() < until and not any(o.owed for o in self._outs.values()):
            tries += 1
            try:
                self._ask_for({name for name in unclear if name not in self._board.printed} or unclear)
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
            if self._compare():
                return
            unclear = {name for name in unclear if self._outs[name].differs or self._outs[name].silent}
            if all(self._board.module(name).silent for name in unclear):
                unclear = {name for name in unclear if self._outs[name].held}       # (the others were safe)
                break
        if unclear:
            self._upset(f"after an interruption {', '.join(sorted(unclear))} cannot be read")

    def _first_things_first(self) -> None:
        """Is every output still as it was set? And what is to be safe is made so, before anything else is read."""
        if self._only_looks:
            return
        if other := {o.name for o in self._outs.values() if not o.owed and o.name not in self._board.printed
                     and (o.differs == 1 or o.is_new and o.expected is not None and not o.silent
                          and o.unread_since is None and not self._board.module(o.name).silent
                          and self._clock() >= o.moves_until)}:
            try:
                self._ask_for(other)                    # one reply may be wrong, and the next round may be far away
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
        self._compare()
        if any(o.owed for o in self._outs.values()):
            self._make_owed_safe()


def _as_it_was(out: OutputState) -> str:
    return f"{out.name} is at its safe value" if out.expected is None else f"{out.name} is still {out.with_unit(out.expected)}"
