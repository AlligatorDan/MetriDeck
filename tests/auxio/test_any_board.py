"""Boards, faults and programs that nobody has thought of, and the rules that hold for all of them, in virtual time. A
number stands for one board and what happens to it: `Case(17)` is always the same.

What is checked, at every command the board gets and every 0.1 s:

* **It ends.** An output that nobody is sure of any more is at its safe value within `limit()`, whatever goes wrong, as
  long as the timer of its firmware runs, or it can be reached. Nothing starts this time anew, except a restart of the
  service: the new one cannot know since when it has been so, nor that the board was being left alone. One whose firmware
  has a timer is no better off than that while the timer does not run, however sure MetriDeck is of it.
* **It is true.** What the view calls safe is safe, whatever the board has said once: that takes two lies. Contact is only
  open if the board has said something lately, what was
  confirmed is so, and `asked` is something somebody has asked for. No input ever shows the value of anything else. After a typed line, it is how the output was found; one
  that cannot report itself is unknown then, until it is made safe.
* **It stays locked** after a Safe State, until somebody enables the board again.
* **Not too often.** `min_poll_ms` and `pacing_ms` are kept.

When all is mended, everything is in order again soon, and works as before."""
from __future__ import annotations

import contextlib
import os
import random
from collections import Counter
from collections.abc import Callable

import pytest

from metrideck.auxio import profile as profile_module
from metrideck.auxio.address import AT
from metrideck.auxio.fields import REPLY
from metrideck.auxio.profile import Exchange
from metrideck.auxio.types import Value
from metrideck.errors import DsoError

from .any_board import TRICK, HarshBoard, a_file, not_safe, part_of
from .rig import Rig

MANY = int(os.environ.get("METRIDECK_RANDOM_BOARDS", "0"))      # so many of each kind instead of a few hundred
REFUSALS = (1, 2, 3, 4, 6, 8, 10, 11)
SPARE = 800             # a register that no file has, and with the safe value of some output


class Case:
    def __init__(self, number: int) -> None:
        self.r = r = random.Random(number)
        profile, self.refused_files = a_file(r)
        self.rig = Rig.__new__(Rig)
        self.rig.start(profile)
        self.board = HarshBoard(r, profile, self.rig.clock)
        self.rig.swap_board(self.board)
        self.board.also = self._a_command
        self.clock, self.settings, self.outputs = self.rig.clock, profile.settings, profile.outputs
        self.modbus = profile.connection.startswith("modbus")
        self.trick = self.board.learns_a_trick(r) if self.outputs and not self.modbus else None
        self.types_one_in = r.choice([8, 8, 2])                 # (some people use the terminal for everything)
        if self.modbus and r.random() < 0.7:                    # (one that the file does not know, and spare registers)
            own = self.settings.device_id
            self.board.places = {(200, "register"): dict.fromkeys(range(8), 0), (own, "register"): {0: 0, 1: 0}}
            if profile.connection == "modbus-tcp":
                self.board.places[255, "register"] = {0: 0}     # (the gateway itself, or what has no number)
            if looks_safe := [out.modbus.pack(float(out.wire(out.safe))) for out in self.outputs.values() if out.modbus.table == "register"]:
                self.board.places[own, "register"] |= dict(enumerate(r.choice(looks_safe), SPARE))
        self.timer, self.printed = profile.goes_safe_by_itself, set(self.rig.io._connect().printed)
        self.lines = list(self.board.prints)
        self.on = [name for name in self.outputs if r.random() < 0.7]
        self.session, self.story = "", []
        self.asked: dict[str, list[Value]] = {name: [out.safe] for name, out in self.outputs.items()}
        self.unsure_since: dict[str, float] = {}
        self.at_the_board: dict[str, float] = {}                # when each module got something last
        self.safe_lines: set[str] = set()
        self.pressed_at = self.lied_at = self.mended_at = self.begins_at = float("-inf")    # (a new service can send nothing before)
        self.lies: list[float] = []
        self.locked_since: int | None = None                    # (so long was the history then)
        self.wrong_now: list[Callable[[str], str]] = []
        self.helpless: set[str] = set()                         # outputs that nobody can switch off just now
        self.pressed: set[tuple[str, Value]] = set()            # what somebody has switched on at the board itself
        self.moving: set[tuple[str, Value]] = set()             # what was on its way there when it was locked
        self.by_hand: set[str] = set()                          # and what has not been safe since: no timer runs for that
        self.ignores: set[str] = set()                          # cannot report itself, and does not do what it was told
        self.board.wrong = lambda line: next(filter(None, (wrong(line) for wrong in self.wrong_now)), "")
        self.broken, self.late_by = False, self.board.late_by   # something is wrong just now
        self.watching, self.slowest, self.polls = False, self.board.own_delay, len(self.rig.io._connect().polls)

    @property
    def io(self):
        return self.rig.io

    @property
    def unseen(self) -> set[str]:
        """Nobody can know that these are not as they were told to be."""
        return self.ignores | self.board.unheard

    # ---- how long things may take --------------------------------------------------------------------------------
    @property
    def one_round(self) -> float:
        """Everything is set, and asked twice, with the pauses its file wants, at the pace of the slowest answer until now. Up
        to half of the messages are signs of life."""
        self.polls = max(self.polls, len(self.io._link.polls) if self.io._link else 0)          # (some have been split)
        answer = min(2 * self.slowest, self.board.reply_s)                  # (a question may wait behind a command)
        messages = 2 * (len(self.outputs) + 2 * self.polls)
        return messages * (self.settings.min_poll_ms / 1000 * self.modbus + self.settings.pacing_ms / 1000
                           + answer + 0.01)

    @property
    def owed(self) -> int:
        """So many messages one module on a serial line has not answered, as far as MetriDeck knows."""
        return max((len(each.sent) for each in getattr(self.io._link, "_owed", {}).values()), default=0)

    @property
    def settles(self) -> float:
        return max((out.settle_ms / 1000 for out in self.outputs.values()), default=0.0)

    def limit(self, name: str) -> float:
        """Nobody is sure what the board does: after `timeout_s` everything is made safe, and if that has not worked after one
        round, with a question that is not answered, it is told no more (but for the message that is just waiting for its
        pause), and after `timeout_s` its timer has run out. (For one that prints how it is, `stale_s` says how long its next
        line may take.)"""
        waits = max(self.settings.timeout_s, self.settings.stale_s if name in self.printed else 0.0)
        return waits + self.one_round + 2 * self.board.reply_s + 2 * self.settles + self.settings.pacing_ms / 1000 \
            + 1.05 * self.settings.timeout_s + 1.0

    @property
    def soon(self) -> float:
        """Nothing goes wrong any more: the board is left alone until its timer has run out, tried again, started, and made
        safe."""
        s = self.settings
        return 1.1 * s.timeout_s + s.timeout_s + s.boot_delay_ms / 1000 + self.board.restarts_on_connect + 3.5 \
            + (s.stale_s if self.printed else 0.0) + 2 * self.one_round + 2 * self.settles

    def looks_again(self) -> None:
        """Nothing is said about an output that nobody has looked at for too long, while something else took up all the time.
        After one more round it is."""
        if any(out.reading and self.io._old_since(out.reading) for out in self.io._outs.values()):
            self.pass_time(self.one_round)

    # ---- the rules -----------------------------------------------------------------------------------------------
    @property
    def lied_twice_at(self) -> float:
        return self.lies[-2] if len(self.lies) > 1 else float("-inf")

    def is_safe(self, name: str) -> bool:
        return self.outputs[name].same(self.board.wanted(name), self.outputs[name].safe)

    def sure(self, name: str, seen: IoView | None = None) -> bool:
        """MetriDeck knows what it does, and says so. (Told to be safe, but not so: only if nobody can know that.)
        `seen`: the view of this very moment, if there is one. It is looked at so often that making it is what takes time."""
        io, view = self.io, (seen or self.io.view()).output(name)
        out, module = io._outs[name], io._board.module(name) if io._link else None
        in_vain = view.state == "sent" and view.asked == view.safe and not self.is_safe(name) and name not in self.unseen
        says_so = view.state in ("away", "sent") or out.typed and not out.spec.readback         # (that nobody knows)
        return io._contact.open and io._contact._before is None and not out.owed and module is not None \
            and not module.misses and says_so and not in_vain and (out.unread_since is None or name in self.printed)

    def look(self) -> None:
        now, view = self.clock.now, self.io.view()
        for name in self.outputs:
            out = view.output(name)
            by_itself = self.timer and name not in self.by_hand
            seldom = not by_itself and not self.io._contact.open and not self.io.away() and \
                now < max(self.pressed_at, self.mended_at) + 31         # (nobody needs it, or knows that somebody was there)
            if self.is_safe(name):
                self.by_hand.discard(name)
            sure = self.sure(name, view) and not (by_itself and self.board.nobody_watches_over(name))
            if self.is_safe(name) or sure or name in self.helpless | self.unseen or self.broken and not by_itself or seldom:
                self.unsure_since.pop(name, None)
            else:
                since = self.unsure_since.setdefault(name, max(now, self.begins_at))
                assert now - since <= (self.limit(name) if by_itself else self.soon + self.settings.poll_s), \
                    f"{name} is {self.board.wanted(name)}, and nobody has been sure of it for {now - since:.1f} s"
            lately = now - max(self.pressed_at, self.lied_twice_at) < self.settings.timeout_s + self.one_round + self.board.takes[name] + (
                self.settings.stale_s if name in self.printed else self.settings.poll_s)
            assert out.state != "safe" or self.is_safe(name) or lately, f"{name} is said to be safe, and is not"
            found = self.io._outs[name].is_new                      # (until it says the same twice, that is what it said last)
            assert found or out.asked is None or any(self.outputs[name].same(out.asked, value) for value in self.asked[name]), \
                f"nobody has asked for {name} = {out.asked}"
        for reading in view.inputs:
            is_so = self.rig.profile.inputs[reading.channel].heard(self.board._inputs[reading.channel]).value
            assert reading.value is None or reading.value == is_so, f"{reading.channel} is {is_so}, and is said to be {reading.value}"
        silent_for, may_be = now - self.board.last_heard_from, self.settings.timeout_s + self.board.reply_s + 0.3
        if self.io._contact._before is not None:                # (after it has said who it is, late answers are awaited)
            may_be += max(3 * self.board.reply_s, 2.0)
        if self.io.away() and view.contact == "open" and (self.printed or self.io._board.polls or self.rig.profile.identify):
            assert silent_for <= may_be + (self.board.prints_every + 0.5) * bool(self.printed), f"contact is open, and it has said nothing for {silent_for:.1f} s"
        if self.locked_since is not None:
            after = [(at, name, value) for at, name, value in self.board.history[self.locked_since:]
                     if not self.outputs[name].same(value, self.outputs[name].safe)
                     and (name, value) not in self.pressed | self.moving]
            assert not after, f"it was locked, and yet {after}"

    def _a_command(self, line: str) -> None:
        if self.watching:
            self.look()                                         # (between two connections nobody is sure of anything)
        now, module = self.clock.now, line[:2] if self.modbus else ""
        pause = max(self.settings.pacing_ms, self.settings.min_poll_ms if self.modbus else 0) / 1000
        assert now - self.at_the_board.get(module, -99.0) >= pause - 1e-6, "too soon"
        self.at_the_board[module] = now

    def pass_time(self, seconds: float, step: float = 0.1) -> None:
        end = self.clock.now + seconds
        while (left := end - self.clock.now) > 1e-6:
            self.rig.pass_time(min(step, left))
            self.look()

    # ---- what programs and people do --------------------------------------------------------------------------------
    def set(self, name: str, value: Value) -> None:
        if value not in self.asked[name]:
            self.asked[name].append(value)
        before, lied = len(self.board.history), self.lied_at
        try:
            serial = self.io.set(self.session, name, value).serial
        except DsoError:
            _ = self.board.outputs
            self.asked[name].append(self.board._outputs[name])  # (this is how it is, then)
            raise
        begun = [] if self.outputs[name].readback else [self.board.wanted(name)]        # (it cannot say when it is there)
        been = [self.board.outputs[name], *begun, *(value for _at, which, value in self.board.history[before:] if which == name)]
        nobody_knows = name in self.unseen or self.broken and not self.answers(name)
        assert lied != self.lied_at or nobody_knows or any(self.outputs[name].same(is_now, value) for is_now in been), \
            f"{name} was said to be {value}, and has been {been}"
        if self.r.random() < 0.8:
            self.io.acknowledge(self.session, serial)

    def answers(self, name: str) -> bool:
        """The board says something when it is set, or can be asked how it is."""
        out = self.outputs[name]
        return out.readback or out.modbus is not None or out.exchange.reply is not None

    def switch_on(self) -> None:
        self.session = self.rig.session()
        self.io.refresh(self.session)
        for name in self.on:
            self.set(name, not_safe(self.r, self.outputs[name]))
            self.io.run_due()                                   # (its thread does that after each call)
        self.watching = True
        self.pass_time(self.settles)                            # (what cannot report itself is there now, too)

    def safe_state(self) -> None:
        begun, was = self.clock.now, self.locked_since
        if was is None and self.board.outputs:
            self.moving = {(name, value) for name, (_at, value) in self.board._moving.items()}
        stop = self.io.safe_state("somebody")
        self.locked_since = len(self.board.history) if was is None else was
        for each in stop.results:
            lied = self.clock.now - self.lied_twice_at < 1 + self.one_round + 2 * self.settles
            assert each.outcome != "confirmed" or self.is_safe(each.channel) or lied, f"{each.channel} was confirmed, and is not safe"
        self.took = self.clock.now - begun
        self.results = stop.results

    def enable(self) -> None:
        view = self.io.view()
        if view.latched:
            self.io.rearm(self.session, view.stop_revision)
        self.locked_since = None

    def restart_the_service(self) -> None:
        """It dies, and the next one knows what is on disk."""
        self.at_the_board.clear()                               # (the next one cannot know when that was)
        self.begins_at = self.clock.now + self.settings.boot_delay_ms / 1000
        self.unsure_since = {name: max(at + self.settings.timeout_s, self.begins_at) for name, at in self.unsure_since.items()}
        self.rig = self.rig.restart_of_the_service()
        self.session = self.rig.session()

    def somebody(self) -> None:
        r, io, does = self.r, self.io, "types" if self.r.randrange(self.types_one_in) == 0 else self.r.choice(
            ["reads", "looks", "sets", "sets", "safe", "enables", "all safe", "ends", "acts", "dies", "waits"])
        self.story.append((round(self.clock.now, 2), does))
        channels = [*self.outputs, *self.rig.profile.inputs]
        with contextlib.suppress(DsoError, ValueError):
            if does == "reads" and channels:
                io.read(self.rig.session("other"), r.choice(channels))
            elif does == "looks":
                io.refresh(self.rig.session("other"))
            elif does == "sets" and self.outputs:
                name = r.choice([*self.outputs])
                self.set(name, r.choice([self.outputs[name].safe, not_safe(r, self.outputs[name])]))
            elif does == "safe":
                self.safe_state()
            elif does == "enables":
                self.enable()
            elif does == "all safe":
                io.all_safe(self.session)
            elif does == "ends":
                io.end_session(self.session, clean=r.random() < 0.5)
                self.session = self.rig.session()
            elif does == "acts" and io.profile.actions:
                self.act()
            elif does == "dies":
                self.restart_the_service()
            elif does == "types" and self.modbus:
                self.by_number(only_looks=r.random() < 0.33)
            elif does == "types":
                self.type_a_line()

    def by_number(self, *, only_looks: bool) -> None:
        """Registers of the file, others, and those of a device that the file does not know."""
        r, p, own = self.r, self.rig.profile, self.settings.device_id
        known = [(200, "register", 0, [r.randrange(2)], None), (own, "register", 60_000, [1], None), (own, "register", 0, [3, 4], None)]
        for name, out in self.outputs.items():
            known += [(out.modbus.device_id or own, out.modbus.table, out.modbus.address, out.modbus.pack(float(out.wire(value))),
                       (name, value)) for value in (out.safe, not_safe(r, out))]
        known += [(a.modbus.device_id or own, a.modbus.table, a.modbus.address,
                   a.modbus.pack(float(next(iter(a.wire(dict.fromkeys(a.params, 5.0)).values()), a.value))), None) for a in p.actions.values()]
        for device in (own, 255):                               # (255 is an address over TCP only)
            known += [(device, "register", at, [there], None) for at, there in self.board.places.get((device, "register"), {}).items()]
        device, table, address, words, does = r.choice(known)
        self.story.append((round(self.clock.now, 2), f"{device} {table} {address} {words}"))
        if only_looks:
            late_by = self.board.late_by
            if self.broken and self.rig.profile.connection == "modbus-rtu" and r.random() < 0.5:
                late, self.board.late_by = [True], r.choice([0.1, 1.2, 3]) * self.board.reply_s
                self.slowest = max(self.slowest, self.board.reply_s)
                self.wrong_now.insert(0, lambda _line: "late_reply" if late and late.pop() else "")
            try:
                self.io.typed.registers(self.session, device, table, address, r.choice([1, 2, 8]))
            finally:
                self.board.late_by = late_by
            return
        if does is not None:
            self.asked[does[0]].append(does[1])
        try:
            self.io.typed.write_register(self.session, device, table, address, words)
        finally:
            self._this_is_how_they_are()
        if r.random() < 0.8:
            self.io.acknowledge(self.session, self.io.typed.serial)

    def _this_is_how_they_are(self) -> None:
        for name in self.outputs:
            self.asked[name].append(self.board.wanted(name))
            self.asked[name].append(self.board._outputs[name])

    def type_a_line(self) -> None:
        """A command of the file, a question, or nonsense."""
        r, p = self.r, self.rig.profile
        known = [(x.send, None) for x in p.reads if x.send is not None]
        for name, out in self.outputs.items():
            known += [(out.exchange.render({"value": out.wire(value)}), (name, value)) for value in (out.safe, not_safe(r, out))]
        known += [(x.render({"timeout_ms": round(1000 * self.settings.timeout_s)}), None) for x in (p.identify, p.keepalive, p.safe)
                  if isinstance(x, Exchange)]
        known += [(a.exchange.render(a.wire(dict.fromkeys(a.params, 5.0))), None) for a in p.actions.values()]
        line, does = (TRICK, self.trick) if self.trick and r.random() < 0.33 else \
            r.choice([*known, ("HELLO", None), ("K1", None), ("k1 on ~ \N{DEGREE SIGN}", None)])
        self.story.append((round(self.clock.now, 2), line))
        if does is not None:
            self.asked[does[0]].append(does[1])
        try:
            self.io.typed.line(self.session, line)
        finally:
            self._this_is_how_they_are()
        if r.random() < 0.8:
            self.io.acknowledge(self.session, self.io.typed.serial)

    def act(self) -> None:
        name = self.r.choice([*self.io.profile.actions])
        self.io.run(self.session, name, dict.fromkeys(self.io.profile.actions[name].params, 5))

    # ---- what goes wrong ---------------------------------------------------------------------------------------------
    def goes_wrong(self) -> None:
        r, board, self.broken = self.r, self.board, True
        devices = sorted({module.device for module in self.io._board.modules} - {0})
        some = {device for device in devices if r.random() < 0.5} or set(devices[:1])
        blind = {name for name, out in self.outputs.items() if not out.readback}
        kind = r.choice(["mute", "silent", "hang", "restart", "cable", "cable", "breaks", "prints nothing", "prints less", "slow",
                         "refused", "refused", "garbled_reply", "lost_command", "lost_reply", "late_reply", "ignored",
                         "reads a fault", "button", "lie"])
        said = kind
        if kind in ("mute", "silent"):
            if devices and r.random() < 0.6:
                getattr(board, f"{kind}_modules").update(some)
                said += f" {some}"
            else:
                setattr(board, kind, True)
        elif kind == "hang":
            board._print(self.clock.now)
            board._hung = True
            self.helpless.update(self.outputs)
        elif kind == "restart":
            board.restart(r.choice([0.2, 1.0]))
        elif kind == "cable":
            out_for = r.choice([0.05, 0.5, 1.5, 4, 1000])
            board.unplug(out_for)
            said += f" {out_for} s"
        elif kind == "prints nothing":
            board.prints = []
        elif kind == "prints less":
            board.prints = self.lines[1:]
        elif kind == "slow":
            board.delay = r.choice([0.9, 1.2, 2.5]) * board.reply_s
            self.slowest = max(self.slowest, board.delay)
        elif kind in ("reads a fault", "button", "lie"):
            if not self.outputs:
                return
            name = r.choice([*self.outputs])
            said += f" {name}"
            if kind == "reads a fault":
                out = self.outputs[name]                        # (one that always seems to be safe is more than one lie)
                board.reads_as[name] = out.faults["broken"] if out.faults else "4321" if out.modbus is None or \
                    out.modbus.type != "bit" else "0" if out.safe == "on" else "1"
                if (value := out.heard(board.reads_as[name]).value) is not None:
                    self.asked[name].append(value)              # (a restarted service takes that as it finds it)
            elif kind == "button":
                self.pressed_at = self.clock.now
                board.change(name, value := not_safe(r, self.outputs[name]))
                self.asked[name].append(value)                  # (what stays as it is found is expected to)
                self.pressed.add((name, value))
                self.by_hand.add(name)
                self.ignores |= {name} & blind
            else:
                self._one_lie()
        else:
            self.ignores |= blind if kind == "ignored" else set()
            self._at_some_commands(kind)
            return
        self.story.append((round(self.clock.now, 2), said))

    def _one_lie(self, after: int = 6) -> None:
        left = [self.r.randint(0, after)]

        def lies() -> str:
            self.lied_at = self.clock.now
            self.lies.append(self.lied_at)
            return "wrong_reply"

        def wrong(line: str) -> str:
            if self._writes(line) or left[0] < 0:
                return ""
            left[0] -= 1
            return lies() if left[0] < 0 else ""
        if self.printed & self.outputs.keys() and self.r.random() < 0.5:
            self.board.prints_a_lie = lies
        else:
            self.wrong_now.append(wrong)

    def goes_wrong_by_hand(self) -> None:
        """What matters to whoever uses the terminal: one kind of message fails for as long as it lasts, or a few times."""
        r, self.broken = self.r, True
        what, which = r.choice(["lost_reply", "lost_command", "late_reply", "late_reply", "refused 1"]), \
            r.choice(["signs of life", "who it is", "what is typed", "all", "nothing"])
        asks_who = getattr(self.rig.profile.identify, "send", None)
        hits = {"signs of life": lambda line: line.startswith("ALIVE"), "who it is": lambda line: line == asks_who,
                "what is typed": lambda line: line == TRICK, "all": lambda line: True, "nothing": lambda line: False}[which]
        if what == "late_reply":
            self.slowest, self.board.late_by = max(self.slowest, self.board.reply_s), r.choice([0.1, 1.2, 3]) * self.board.reply_s
        self._fails(what, which, hits, r.choice([1, 2, 3, 4, 1000]))

    def _writes(self, line: str) -> bool:
        return line[3:5] in ("05", "06", "10") if self.modbus else " " in line and not line.startswith("ALIVE")

    def _at_some_commands(self, what: str) -> None:
        """For a while, at all commands, at some, or at one kind of them."""
        r = self.r
        if what == "refused":
            what += f" {r.choice(REFUSALS)}"
        elif what == "late_reply":
            self.slowest = max(self.slowest, self.board.reply_s)
        which, some = r.choice(["all", "some", "safe values", "writes", "reads", *["signs of life"] * (3 if self.timer else 1)]), \
            part_of(r, r.choice([30, 60]))
        hits = {"all": lambda line: True, "some": some, "safe values": lambda line: line in self.safe_lines,
                "signs of life": lambda line: line.startswith("ALIVE"),
                "writes": self._writes, "reads": lambda line: not self._writes(line)}[which]
        self._fails(what, which, hits, r.choice([1, 3, 1000, 1000]))

    def _fails(self, what: str, which: str, hits: Callable[[str], bool], times: int) -> None:
        def wrong(line: str) -> str:
            nonlocal times
            if times and hits(line):
                times -= 1
                return what
            return ""
        self.wrong_now.append(wrong)
        self.story.append((round(self.clock.now, 2), f"{what} at {which}, {times} times"))

    def is_mended(self) -> None:
        board = self.board
        board.mute = board.silent = False
        board.mute_modules.clear()
        board.silent_modules.clear()
        board.reads_as.clear()
        self.wrong_now.clear()
        board.prints_a_lie, board.late_by = None, self.late_by
        if board._hung:
            board.restart()
        self.helpless.clear()
        board.prints = list(self.lines)
        board.catches_up()
        board.plug_in()
        self.story.append((round(self.clock.now, 2), "mended"))
        self.mended_at, self.broken = self.clock.now, False


# ---- the cases ---------------------------------------------------------------------------------------------------------
def told(what: Callable[[Case], None]) -> Callable[[int], None]:
    def tell(number: int) -> None:
        case = Case(number)
        try:
            what(case)
        except (AssertionError, DsoError) as exc:
            raise AssertionError(f"case {number}: {type(exc).__name__}: {exc}\n{case.story}\n{case.io.view().note}\n"
                                 f"{case.rig.profile.data}\n" + "\n".join(map(str, case.io.errors()[-4:]))) from exc
    return tell


def _is_in_order(case: Case) -> None:
    """A program can do everything, and nothing goes wrong meanwhile."""
    io, r, profile = case.io, case.r, case.rig.profile
    cannot_be_asked = profile.actions and not (io._board.polls or profile.identify)
    for _ in range(3 if cannot_be_asked else 2):                # (that the board has restarted may only show now)
        if io.view().controller != case.session:
            case.session = case.rig.session()
        io.refresh(case.session)
        case.pass_time(0.1 + case.one_round if case.mended_at > 0 else 0.0)
        if cannot_be_asked:
            try:
                case.act()
            except DsoError:                                    # (an interruption since shows at the first command)
                case.pass_time(case.soon)
    if case.printed:                                            # (the first line comes that long after it was connected)
        case.pass_time(1.5 * case.board.prints_every + 0.5)
    errors = io.view().error_count
    for name in case.on:
        case.set(name, not_safe(r, case.outputs[name]))
        case.pass_time(0.3)
    stale = [each for each in (*io.view().outputs, *io.view().inputs) if getattr(each, "fault", None) == "stale"]
    assert not stale, f"these are said to be too old: {stale}"
    for name in profile.inputs:
        reading = io.read(case.session, name)
        assert reading.value is not None or reading.fault == "open", f"{name} cannot be read: {reading!r}"
    for _ in range(min(2, len(profile.actions))):
        case.act()
    for _ in range(2):
        before = io.view().error_count
        if case.modbus:
            with contextlib.suppress(DsoError):                 # (there is no such register, or device)
                case.by_number(only_looks=True)
            with contextlib.suppress(DsoError):
                case.by_number(only_looks=False)
        else:
            case.type_a_line()
        case.looks_again()
        view = io.view()
        errors += (view.error_count - before) * case.modbus
        assert view.controller == case.session, f"control is lost: {view.note}"
        for name, out in case.outputs.items():
            assert not out.readback or out.same(view.output(name).value, case.board.outputs[name]), f"{name} reads {view.output(name)}"
            assert (view.output(name).state == "safe") is (out.readback and case.is_safe(name)), f"{name} is {view.output(name)}"
        case.pass_time(0.3)
    case.safe_state()
    assert {each.outcome for each in case.results} <= {"confirmed", "unconfirmed"}, f"not safe: {case.results}"
    assert case.took <= 2 * case.one_round + case.settles + 1.0 + (case.settings.stale_s if case.printed else 0.0), f"a Safe State took {case.took:.1f} s"
    assert all(case.is_safe(name) for name in case.outputs), f"after a Safe State: {case.board.outputs}"
    case.pass_time(1.0)
    case.enable()
    assert io.view().error_count == errors, "nothing was wrong, but: " + "; ".join(e.why for e in io.errors()[-3:])


@told
def healthy(case: Case) -> None:
    """A board that works, whatever its file says, does all it is told, and keeps what a program has switched on."""
    case.switch_on()
    begun, errors = len(case.board.history), case.io.view().error_count      # (it may have been starting just now)
    case.pass_time(min(130, 10 + 2.2 * case.settings.poll_s), 0.5)
    view = case.io.view()
    assert not case.on or view.controller == case.session and view.contact == "open", f"control is lost: {view.note}"
    assert case.board.history[begun:] == [], f"by itself: {case.board.history[begun:]}"
    assert not view.note and view.error_count == errors, f"nothing is wrong, but it says: {view.note or view.last_error}"
    _is_in_order(case)
    if case.outputs and case.timer:
        for name in case.on:
            case.set(name, not_safe(case.r, case.outputs[name]))
        case.watching = False
        found = case.io.check_timer(case.session, 1.1 * case.settings.timeout_s + 0.3 + case.settles)
        assert all(found[name].value == out.safe for name, out in case.outputs.items() if out.readback), f"its timer has not run out: {found}"


@told
def bears_it(case: Case) -> None:
    """One lost, late, garbled or wrong answer is nothing: whatever was on stays on, and the program in control."""
    r = case.r
    case.switch_on()
    begun = len(case.board.history)
    case.pass_time(r.uniform(0.1, 2.0))
    kind, hits = r.choice(["lost_reply", "late_reply", "garbled_reply", "lost_command", "wrong_reply"]), part_of(r, 50)
    left = [1]

    def once(line: str) -> str:
        if left[0] and not case._writes(line) and hits(line):
            left[0], case.lied_at = 0, case.clock.now
            case.story.append((round(case.clock.now, 2), f"{kind} at {line}"))
            return kind
        return ""
    case.wrong_now.append(once)
    case.pass_time(min(70, 5 + 1.1 * case.settings.poll_s))
    view = case.io.view()
    assert not case.on or view.controller == case.session and view.contact == "open", f"control is lost: {view.note}"
    assert case.board.history[begun:] == [], f"by itself: {case.board.history[begun:]}"


@told
def faulty(case: Case) -> None:
    """Whatever goes wrong, two things at once too, and whatever people do meanwhile."""
    r, timeout = case.r, case.settings.timeout_s
    case.switch_on()
    case.safe_lines = {line for line in case.board.received if case._writes(line)}
    case.pass_time(r.uniform(0.1, 3))
    for last in [False] * r.randint(0, 3) + [True]:
        for _ in range(r.choice([1, 1, 2])):
            case.goes_wrong()
        for _ in range(r.randint(0, 3)):
            case.pass_time(r.uniform(0.05, 1.5 * timeout))
            case.somebody()
            case.look()
        case.pass_time(3 * timeout + 5 if last else r.uniform(0.05, 1.5 * timeout))
        case.is_mended()
        if not last:
            case.pass_time(r.uniform(0.05, timeout))
    _recovers(case, case.owed)


@told
def by_hand(case: Case) -> None:
    """Somebody tries things out in the terminal, on a board of which one thing does not work, and that lies once."""
    r, timeout = case.r, case.settings.timeout_s
    case.switch_on()
    case.pass_time(r.uniform(0.1, 1))
    for _ in range(r.randint(1, 4)):
        case.goes_wrong_by_hand()
        lies_at = r.randint(0, 4)
        for n in range(r.randint(1, 3)):
            if n == lies_at:
                case._one_lie(after=2)
            with contextlib.suppress(DsoError, ValueError):
                if case.modbus:
                    case.by_number(only_looks=r.random() < 0.7)
                else:
                    case.type_a_line()
            case.look()
        case.pass_time(r.choice([0.5, 1.5, 5]) * timeout + 1)
        case.is_mended()
        case.pass_time(r.uniform(0.05, timeout))
        if case.outputs and r.random() < 0.3:
            with contextlib.suppress(DsoError):
                case.enable()
                case.set(name := r.choice([*case.outputs]), not_safe(r, case.outputs[name]))
    _recovers(case, case.owed)


@told
def noisy(case: Case) -> None:
    """A cable that loses a part of all messages for minutes: what was never answered, and never will be, is no reason to be
    unsure of anything any more, once as many questions have been answered."""
    r = case.r
    case.switch_on()
    share, kinds = r.choice([1, 5, 20, 50, 80]), r.sample(["lost_command", "lost_reply", "garbled_reply", "late_reply"], r.randint(1, 3))
    case.wrong_now.append(lambda _line: r.choice(kinds) if r.randrange(100) < share else "")
    case.broken, case.slowest = True, max(case.slowest, case.board.reply_s)
    case.story.append((round(case.clock.now, 2), f"{share} % {kinds}"))
    until = case.clock.now + r.choice([30, 60, 180])
    while case.clock.now < until:
        case.pass_time(r.uniform(0.5, 15))
        case.somebody()
    case.is_mended()
    lost = case.board.unanswered                                # (also what was sent while it was starting)
    assert case.owed <= lost, f"{case.owed} messages are said to have no answer yet, but {lost} were lost"
    _recovers(case, lost)


def _recovers(case: Case, lost: int) -> None:
    """All has been mended: after a while everything is in order, by itself. That takes one question for each message that a
    module on a serial line has not answered, and in the worst case all others are asked between two of them."""
    catches_up_in = 0.0 if case.rig.profile.connection == "modbus-tcp" else \
        lost * case.polls * (case.rig.profile.pause_s + case.board.reply_s)
    looks_again = (max(case.pressed_at, case.mended_at) if case.by_hand else case.pressed_at) + case.settings.poll_s \
        + case.one_round + 31           # (nobody notices it before that: a board that is needed for nothing is tried every 30 s)
    case.pass_time(case.soon + max(0.0, looks_again - case.clock.now) + catches_up_in)
    for name in case.outputs.keys() - case.unseen:
        assert case.is_safe(name) or case.sure(name), \
            f"{name} is still {case.board.wanted(name)}, {case.clock.now - case.mended_at:.1f} s after all was mended"
        assert not case.io._outs[name].is_new, f"{name} has not said the same twice since a typed line"
    if case.r.random() < 0.5:
        case.restart_the_service()
        case.pass_time(case.soon)
    case.safe_state()                                           # (that puts right what nobody can see)
    case.ignores.clear()
    case.enable()
    _is_in_order(case)


def few(kind: Callable[[int], None], numbers: int, *, only_one_in: int = 1) -> None:
    each = max(1, max(10, MANY // 20) // only_one_in)
    for number in range(each * numbers, each * numbers + each):
        kind(number)


@pytest.mark.parametrize("numbers", range(20))
def test_a_healthy_board_does_all_it_is_told(numbers):
    few(healthy, numbers)


@pytest.mark.parametrize("numbers", range(20))
def test_one_bad_answer_is_nothing(numbers):
    few(bears_it, numbers)


@pytest.mark.parametrize("numbers", range(20))
def test_whatever_goes_wrong(numbers):
    few(faulty, numbers)


@pytest.mark.parametrize("numbers", range(20))
def test_somebody_at_the_terminal(numbers):
    few(by_hand, numbers, only_one_in=5)                        # (each takes several times as long as the others)


@pytest.mark.parametrize("numbers", range(20))
def test_minutes_of_lost_messages(numbers):
    few(noisy, numbers, only_one_in=5)


def test_every_key_a_file_may_have_is_tried():
    """Whoever adds one to the format adds it here, too."""
    known = {*profile_module._TOP, *profile_module._SETTINGS, *profile_module._OUTPUT, *AT, *REPLY, "send", "params", "value"}
    used: Counter[str] = Counter()

    def count(data: object) -> None:
        if isinstance(data, dict):
            used.update(str(key) for key in data)
        for each in data.values() if isinstance(data, dict) else data if isinstance(data, list) else ():
            count(each)
    for number in range(400):
        count(a_file(random.Random(number))[0].data)
    assert {key for key in known if used[key] < 5} == set()
