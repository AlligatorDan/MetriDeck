"""Boards and faults that nobody has thought of. Random description files, random faults, and the rules that hold for all
of them, in virtual time. A number stands for one board and what happens to it: `case(17)` is always the same."""
from __future__ import annotations

import contextlib
import random
import zlib
from collections.abc import Callable
from typing import Any

import pytest

from metrideck.auxio.profile import IoProfile, parse_io_profile
from metrideck.errors import DsoError, ExchangeFailed

from .rig import KEEPALIVE, Rig

ON_OFF = {"values": {"off": 0, "on": 1}, "safe": "off"}


# ---- any board -------------------------------------------------------------------------------------------------------
def _settings(r: random.Random) -> dict[str, Any]:
    return {"format": 1, "id": "any", "display_name": "Any board", "archetype": "io",
            "timeout_s": r.choice([1, 2, 5]), "poll_s": r.choice([0.2, 1, 1, 5, 60]), "stale_s": r.choice([3, 5, 10]),
            "boot_delay_ms": r.choice([0, 0, 500, 1000]), "reply_timeout_ms": r.choice([100, 250])}


def _speaks_text(r: random.Random) -> dict[str, Any]:
    names, how = [f"k{n}" for n in range(1, r.randint(2, 6))], r.choice(["asked", "printed", "mixed"])
    outputs, said = {}, {"asked": [], "printed": [], "nothing": []}
    for name in names:
        says = r.choice(["asked", "printed", "nothing"]) if how == "mixed" else how if r.random() < 0.8 else "nothing"
        said[says].append(name)
        outputs[name] = {"send": f"{name.upper()} {{value}}", **ON_OFF, **({"readback": "none"} if says == "nothing" else {}),
                         **({"reply": "OK"} if r.random() < 0.7 else {})}
    for name in ("t", "u"):
        said["printed" if how == "printed" else "asked" if how == "asked" else r.choice(["asked", "printed"])].append(name)
    reads = []
    for says in ("asked", "printed"):
        while said[says]:
            group = [said[says].pop(0) for _ in range(min(len(said[says]), r.randint(1, 4)))]
            line = {"reply": " ".join(f"{name.upper()}={{{name}}}" for name in group)}
            reads.append({"send": f"{group[0].upper()}?", **line} if says == "asked" else line)
    return {**_settings(r), "connection": "serial", "outputs": outputs, "reads": reads,
            "inputs": {name: {"unit": "V", "min": 0, "max": 100} for name in ("t", "u")},
            **({"identify": {"send": "ID?", "reply": "any"}} if r.random() < 0.8 else {}),
            **r.choice([{"keepalive": KEEPALIVE}, {"keepalive": KEEPALIVE}, {"keepalive": "any"}])}


def _speaks_modbus(r: random.Random) -> dict[str, Any]:
    devices, outputs, inputs = range(1, r.choice([1, 1, 2, 3]) + 1), {}, {}
    settings = _settings(r)
    for device in devices:
        for n in range(r.randint(0 if device > 1 else 1, 5)):
            outputs[f"k{device}{n}"] = {"coil": n * r.choice([1, 1, 3]) + 10 * n, "device_id": device, "safe": "off",
                                        **({"readback": "none"} if r.random() < 0.2 else {})}
        for n in range(r.randint(0, 8)):
            inputs[f"t{device}{n}"] = {"register": 100 + n, "device_id": device}
    longest = 250 * settings["timeout_s"]
    return {**settings, "connection": r.choice(["modbus-rtu", "modbus-tcp"]), "outputs": outputs, "inputs": inputs,
            "identify": {"register": 0, "value": 7}, "keepalive": "any",
            "min_poll_ms": r.choice([0, 100, 100, longest])}


def a_board(r: random.Random) -> IoProfile:
    while True:
        with contextlib.suppress(ValueError):               # (not every combination is allowed)
            return parse_io_profile(r.choice([_speaks_text, _speaks_modbus])(r), source="test")


class Case:
    """A program has switched outputs on. `sure()` until now: MetriDeck knows what each of them does."""

    def __init__(self, number: int) -> None:
        self.r = r = random.Random(number)
        self.rig = rig = Rig.__new__(Rig)
        Rig.start(rig, a_board(r))
        rig.board.prints_every = r.choice([0.1, 0.5, 0.9])
        self.lines, self.printed = list(rig.board.prints), rig.io._connect().printed
        if r.random() < 0.3:                                    # (its file says too much)
            rig.board.highest_register = r.randint(100, 107)
        self.breaks: Callable[[str], bool] = lambda line: False
        self.heard_at: dict[str, float] = {}
        many = [out.modbus.device_id for out in rig.profile.outputs.values() if out.modbus]
        self.one_round = max(map(many.count, many), default=0) * rig.profile.settings.min_poll_ms / 1000
        rig.board.before = self._before
        self.session, self.on = "", [name for name in rig.profile.outputs if r.random() < 0.8] or [*rig.profile.outputs][:1]
        self.sure_at: dict[str, float] = {}                     # (they are being switched on)

    def _before(self, _n: int, line: str) -> None:
        if self.sure_at:
            self.look()                                         # (between two connections nobody is sure of anything)
        if "modbus" in self.rig.profile.connection:
            device, now = line[:2], self.rig.clock.now
            assert now - self.heard_at.get(device, -99.0) >= self.rig.profile.settings.min_poll_ms / 1000 - 1e-6, "too soon"
            self.heard_at[device] = now
        if self.breaks(line):
            for stream in self.rig.board._streams:
                stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")

    def switch_on(self) -> None:
        self.session = self.rig.session()
        for name in self.on:
            self.rig.io.set(self.session, name, "on")
            assert self.sure(name)
            self.rig.io.run_due()                           # (its thread does that after each call)
        self.sure_at = dict.fromkeys(self.on, self.rig.clock.now)

    # ---- what MetriDeck is sure of ---------------------------------------------------------------------------
    def sure(self, name: str) -> bool:
        io = self.rig.io
        out, module = io._outs[name], io._board.module(name) if io._link else None
        return io._contact.open and io._contact._before is None and not out.owed \
            and module is not None and not module.misses and io.view().output(name).state in ("away", "sent") \
            and (out.unread_since is None or name in io._board.printed)         # (its next line is yet to come)

    def look(self) -> None:
        """Nothing stays on for longer than twice `timeout_s` once nobody is sure of it, and with `min_poll_ms` the outputs of
        a module go off one after the other. (For a board that prints how they are, `stale_s` says how long its next line may
        take. And one that breaks the connection only at some of its commands is made safe as far as it goes.)"""
        now, settings = self.rig.clock.now, self.rig.profile.settings
        for name in self.on:
            waits = settings.stale_s if name in self.printed else 0.0
            limit = max(waits, settings.timeout_s) + settings.timeout_s + 0.7 + self.one_round
            if self.rig.board.outputs[name] == "off" or self.sure(name):
                self.sure_at[name] = now
            assert now - self.sure_at[name] <= limit, f"{name} is on, and nobody is sure of it for {now - self.sure_at[name]:.1f} s"

    def pass_time(self, seconds: float, step: float = 0.1) -> None:
        end = self.rig.clock.now + seconds
        while (left := end - self.rig.clock.now) > 1e-6:
            self.rig.pass_time(min(step, left))
            self.look()

    # ---- what goes wrong ---------------------------------------------------------------------------------------
    def goes_wrong(self) -> str:
        r, board = self.r, self.rig.board
        devices = sorted({m.device for m in self.rig.io._board.modules} - {0})
        some = {d for d in devices if r.random() < 0.5} or set(devices[:1])
        kind = r.choice(["mute", "silent", "breaks", "breaks at some", "breaks after who", "prints nothing", "prints less",
                         "cable", "nothing"])
        if kind in ("mute", "silent"):
            if devices and r.random() < 0.6:
                getattr(board, f"{kind}_modules").update(some)
                kind += f" {some}"
            else:
                setattr(board, kind, True)
        elif kind == "breaks":
            self.breaks = lambda line: True
        elif kind == "breaks at some":
            salt, part = r.randrange(1000), r.choice([30, 60])
            self.one_round *= 2                                 # (who it is, and off, each time)
            self.breaks = lambda line: zlib.crc32(f"{salt}{line}".encode()) % 100 < part
        elif kind == "breaks after who":
            self.breaks = lambda line: line not in ("ID?", "01 03 00 00 00 01")
        elif kind == "prints nothing":
            board.prints = []
        elif kind == "prints less":
            board.prints = self.lines[1:]
        elif kind == "cable":
            board.unplug(r.choice([0.05, 0.5, 1.5, 4]))
        return kind

    def is_mended(self) -> None:
        board = self.rig.board
        board.mute = board.silent = False
        board.mute_modules.clear()
        board.silent_modules.clear()
        board.prints, self.breaks = list(self.lines), lambda line: False
        board.plug_in()

    # ---- what people do meanwhile ----------------------------------------------------------------------------------
    def somebody(self) -> str:
        r, io = self.r, self.rig.io
        does = r.choice(["reads", "looks", "sets", "safe", "ends", "restart"])
        with contextlib.suppress(DsoError, ValueError):
            if does == "reads":
                io.read(self.rig.session("other"), r.choice([*self.rig.profile.outputs, *self.rig.profile.inputs]))
            elif does == "looks":
                io.refresh(self.rig.session("other"))
            elif does == "sets":
                io.set(self.session, r.choice(self.on), r.choice(["on", "off"]))
            elif does == "safe":
                for result in io.safe_state("somebody").results:
                    assert result.outcome != "confirmed" or self.rig.board.outputs[result.channel] == "off"
            elif does == "ends":
                io.end_session(self.session, clean=r.random() < 0.5)
            else:                                           # the service dies, and the next one knows what is on disk
                self.rig = self.rig.restart_of_the_service()
                self.heard_at.clear()
                self.session = self.rig.session()
                self.sure_at = dict.fromkeys(self.on, self.rig.clock.now)
        return does


# ---- the rules ---------------------------------------------------------------------------------------------------------
def healthy(number: int) -> None:
    """A board that works, whatever its file says, keeps what a program has switched on."""
    case = Case(number)
    rig = case.rig
    case.switch_on()
    begun = rig.clock.now
    case.pass_time(min(130, 10 + 2.2 * rig.profile.settings.poll_s), 0.5)
    view = rig.io.view()
    assert view.controller == case.session and view.contact == "open", view.note
    assert [(at, name) for at, name, value in rig.board.history if at > begun and name in case.on] == []
    assert not view.note


def faulty(number: int) -> None:
    """Whatever goes wrong, and whatever people do meanwhile: the timer of the board gets its chance."""
    case = Case(number)
    story = []
    try:
        case.switch_on()
        case.pass_time(case.r.uniform(0.1, 3))
        for last in [False] * case.r.randint(0, 3) + [True]:
            timeout = case.rig.profile.settings.timeout_s
            story.append((round(case.rig.clock.now, 2), case.goes_wrong()))
            for _ in range(case.r.randint(0, 3) if last or case.r.random() < 0.3 else 0):
                case.pass_time(case.r.uniform(0.05, 1.5 * timeout))
                story.append((round(case.rig.clock.now, 2), case.somebody()))
                case.look()
            case.pass_time(3 * timeout + 5 if last else case.r.uniform(0.05, 1.5 * timeout))
            case.is_mended()
            if not last:
                case.pass_time(case.r.uniform(0.05, timeout))
        case.pass_time(2 * case.rig.profile.settings.timeout_s + 15, 0.5)
        view = case.rig.io.view()
        for name in case.on:                                # in the end everything is in order again
            assert case.rig.board.outputs[name] == "off" or case.sure(name), (name, view.output(name), view.note)
    except AssertionError as exc:
        raise AssertionError(f"case {number}: {exc}\n{story}\n{case.rig.profile.text or case.rig.profile}") from exc


@pytest.mark.parametrize("numbers", range(10))
def test_a_healthy_board_keeps_what_was_switched_on(numbers):
    for number in range(20 * numbers, 20 * numbers + 20):
        healthy(number)


@pytest.mark.parametrize("numbers", range(10))
def test_nothing_stays_on_that_nobody_is_sure_of(numbers):
    for number in range(20 * numbers, 20 * numbers + 20):
        faulty(number)
