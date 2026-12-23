"""Guided bench test of MetriDeck's output safety on a real supply or load. A person is at the instrument.

    python tools/bench_outputs.py steps                                 what there is
    python tools/bench_outputs.py rehearse [--model siglent-sdl1020x]   all of it on a simulated instrument
    python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50 --only look
    python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50

Everything goes through a real MetriDeck service of its own (own folder, own instrument list: yours are not touched),
which writes down every exchange with its time. Low limits: 3.3 V / 0.1 A, a load at 0.05 A. Nothing is switched on if the
instrument says that it is set to more than 5 V or 0.5 A.

* `--only look` sends nothing but questions, also when something goes wrong.
* Any other step switches. Before the first one you are asked about the wiring, everything is switched off, and you are
  asked about each output; before the first one that switches on, one ON and OFF is looked at and measured. These steps are
  added if you do not choose them.
* What you see counts, not what the instrument reports. That an output is off, on where it has to be, or independent is
  taken from a clear yes only: with "no" or "can't tell" nothing is confirmed, and the test stops. You are asked wherever
  an OFF should come by itself, and in the end about each output; after an ordinary OFF only the first time.
* Before every ON the supply itself has to say that its outputs are independent and that no timer is on.
* CH3 of a supply has no current limit: its step runs only if you name it (`--only silent_output`).
* It ends with a Safe State, before anything else, and asks you to look at each output. That is part of the result.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve()
HOLD_S = 3.0                    # an output that reads ON this soon after a confirmed OFF is switched off again
SEEN_S = 0.5                    # and how exactly that can be told from the wire
SILENT_S = 10.0                 # the person hears of a try to switch off that takes longer
MOST = {"V": 5.0, "A": 0.5}     # nothing is switched on at more than that, by what the instrument itself says it is set to


class Word(NamedTuple):
    """The bits of a supply's status word that say how its outputs are coupled, and whether a timer is on."""
    query: str
    coupling: int
    independent: int
    parallel: int                   # (series: neither of the two)
    timers: int


WORD = {"siglent-spd3303x": Word("SYSTem:STATus?", 0b1100, 0b0100, 0b1000, 0b1100_0000)}    # (its manual; not yet seen)
now = time.perf_counter             # one clock for all processes of this computer
# a Ctrl-C here, or this window being closed, is for this script alone: the service has to live to switch everything off
APART = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt" \
    else {"start_new_session": True}


# ---- the service, with every exchange written down -------------------------------------------------------------
class Logged:
    """A transport that writes down what goes over it."""

    def __init__(self, inner, log, name: str) -> None:
        self._inner, self._log, self._name = inner, log, name

    def __getattr__(self, attr: str):
        return getattr(self._inner, attr)

    def _note(self, kind: str, at: float, **kw) -> None:
        self._log.write(json.dumps({"id": self._name, "kind": kind, "at": at, "end": now(), **kw}) + "\n")
        self._log.flush()

    def _do(self, kind: str, call, cmd: str):
        at = now()
        try:
            got = call(cmd)
        except BaseException as exc:
            self._note(kind, at, cmd=cmd, error=repr(exc))
            raise
        self._note(kind, at, cmd=cmd, **({"reply": got} if kind == "query" else {}))
        return got

    def write(self, cmd: str) -> None:
        self._do("write", self._inner.write, cmd)

    def query(self, cmd: str) -> str:
        return self._do("query", self._inner.query, cmd)

    def close(self) -> None:
        self._note("close", now())
        self._inner.close()


def simulated_port(address: str) -> None:
    """(rehearsing) Every serial port of this process is the simulated instrument at `address`."""
    import serial
    from serial.urlhandler.protocol_socket import Serial as OverSocket

    class Simulated(OverSocket):
        def open(self) -> None:
            self.port = f"socket://{address}"
            super().open()
    serial.Serial = Simulated


def serve(folder: Path, simulated: str | None = None) -> int:
    from metrideck.service import app, server

    if simulated:
        simulated_port(simulated)
    log = open(folder / "wire.jsonl", "a", encoding="utf-8")
    real = app._instruments

    def instruments(fake: bool) -> dict:
        def opened(config):
            at = now()
            link = Logged(server._open_serial_link(config), log, config.id)
            link._note("open", at)
            return link
        return {**real(fake), "open_fluke_link": opened}
    app._instruments = instruments
    return app.main(["--no-tray", "--idle-minutes", "600"])


def program(name: str, wants: dict) -> int:
    """A script that switches on, says so, and then does nothing until it is killed, or until the test is gone: its end
    of the input is closed then, however that came about."""
    from metrideck.outputs.client import OutputClient
    from metrideck.service.endpoint import read_endpoint

    c = OutputClient.connect(read_endpoint(), name, name="bench script", deadline_s=40)
    try:
        switched_on(thing_of(wants), wants["model"], c, wants["value"])
    except Exception as exc:  # noqa: BLE001 - the test says why, and ends
        print(f"{type(exc).__name__}: {exc}", flush=True)
        return 1
    print("on", flush=True)
    sys.stdin.read()
    os._exit(1)                         # (as if killed: what it switched on goes off)


# ---- a simulated instrument on a TCP port, for rehearsing ------------------------------------------------------
class SimServer:
    """`SimInstrument` behind a socket. It outlives the service, as an instrument does. `coupling`, `timers`: what a
    supply that has them says of that in its status word (`WORD`)."""

    def __init__(self, model: str) -> None:
        from metrideck.drivers.loader import REGISTRY
        from metrideck.outputs.sim import SimInstrument

        self.sim = SimInstrument(REGISTRY.get(model).profile)
        self.word = WORD.get(model)
        self.coupling, self.timers = (self.word.independent, 0) if self.word else (0, 0)
        real = self.sim._interpret

        def interpret(cmd: str) -> str | None:
            got = real(cmd)
            if self.word and got and cmd == self.word.query:
                got = f"0x{int(got, 16) | self.coupling | self.timers:04X}"
            return got
        self.sim._interpret = interpret
        self.outages = 0                # a connection from before the last one is dead: nothing on it arrives any more
        self.plugged = False
        self.port = 0
        self.plug(True)
        self.address = f"127.0.0.1:{self.port}"

    def couple(self, bits: int) -> bool:
        """(its Ser and Para keys)"""
        self.coupling = bits
        return True

    def _accept(self, listener: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while True:
                sock, _ = listener.accept()
                threading.Thread(target=self._talk, args=(sock, self.outages), daemon=True).start()

    def _talk(self, sock: socket.socket, since: int) -> None:
        conn = self.sim.connect()
        with contextlib.suppress(OSError):
            for line in sock.makefile("r", encoding="ascii", newline="\n"):
                if self.outages != since:
                    continue
                conn.write(line)
                while conn.replies:
                    sock.sendall((conn.replies.popleft() + "\n").encode())

    def plug(self, there: bool) -> None:
        """The cable. Pulled, nothing arrives and nothing answers; nobody is told so."""
        if there and not self.plugged:
            self.listener = socket.create_server(("127.0.0.1", self.port))
            self.port = self.listener.getsockname()[1]
            threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()
        elif not there:
            self.outages += 1
            with contextlib.suppress(OSError):
                self.listener.shutdown(socket.SHUT_RDWR)
            self.listener.close()
        self.plugged = there


# ---- the person --------------------------------------------------------------------------------------------------
class Stop(Exception):
    """The person, or a result, says that it is not safe or not sensible to go on."""


class Screen:
    """What the person is told. If that cannot be shown, nothing goes on (`Stop`); but it never gets in the way of
    switching off (`ending`)."""

    ending = False

    def __call__(self, text: str = "") -> None:
        try:
            try:
                print(text, flush=True)
            except UnicodeEncodeError:
                print(text.encode("ascii", "replace").decode(), flush=True)
        except (OSError, ValueError) as exc:
            if not self.ending:
                raise Stop(f"nothing can be shown any more: {exc}") from exc
            with contextlib.suppress(OSError, ValueError):
                sys.stderr.write(text + "\n")


say = Screen()


class Person:
    """Asks the one at the bench. `sim`: the simulated instrument of a rehearsal, where `sim=` of a question is what is
    done or answered instead."""

    def __init__(self, sim: SimServer | None) -> None:
        self.sim = sim

    @staticmethod
    def _typed(prompt: str) -> str:
        """What is typed after the question was shown, not what was typed before."""
        if sys.stdin is not None and sys.stdin.isatty():
            if os.name == "nt":
                import msvcrt
                while msvcrt.kbhit():
                    msvcrt.getwch()
            else:
                import termios
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
        return input(prompt)

    def ready(self, prompt: str) -> None:
        if self.sim is None:
            self._typed(f"     {prompt}")

    def do(self, text: str, sim=None) -> None:
        say(f"\n  >> {text}")
        if self.sim is None:
            self._typed("     Enter when done: ")
        elif sim is not None:
            sim()

    def ask(self, text: str, sim=None) -> bool | None:
        """True, False, or None for "can't tell"."""
        say(f"\n  ?? {text}")
        if self.sim is not None:
            got = sim() if sim is not None else True
            say(f"     (rehearsal: {got})")
            return got
        while True:
            a = self._typed("     y / n / ? (can't tell): ").strip().lower()
            if a in ("y", "n", "?"):
                return {"y": True, "n": False, "?": None}[a]

    def number(self, text: str, sim=None) -> float | None:
        say(f"\n  ?? {text}")
        if self.sim is not None:
            return sim() if sim is not None else None
        while True:
            a = self._typed("     number (Enter: there is none): ").strip().replace(",", ".")
            if not a:
                return None
            with contextlib.suppress(ValueError):
                if math.isfinite(got := float(a)):
                    return got

    def note(self) -> str:
        return "" if self.sim is not None else self._typed("     Anything you noticed? (Enter for nothing) ").strip()


# ---- a supply's output, or a load's input ------------------------------------------------------------------------
class SupplyOutput:
    unit = "V"
    fine = 0.011                    # how far a setting may be off (an instrument may round to 10 mV)
    met = 0.01                      # and, besides 2 %, a meter

    def __init__(self, ch: str, amps: float) -> None:
        self.ch, self.amps = ch, amps

    def set(self, c, value: float):
        return c.apply(self.ch, volts=value, amps=self.amps).output

    def switch(self, c, on: bool, seen=None, **kw):
        if on:
            self.must_be_within(seen)
            kw.update(expect_volts=seen.v_set, expect_amps=seen.i_set)
        return c.apply(self.ch, on=on, **kw).output

    def must_be_within(self, seen) -> None:
        """The last look at what it would come on with: what it made of its settings, not what it was asked for."""
        for value, unit in ((seen.v_set, "V"), (seen.i_set, "A")):
            if value is None or not 0 <= value <= MOST[unit]:
                raise Stop(f"{self.ch} is set to {value} {unit}, and nothing is switched on at more than {MOST[unit]:g} {unit}")

    def near(self, is_, wanted: float) -> bool:
        return is_ is not None and abs(is_ - wanted) <= self.off_by(wanted)

    def off_by(self, wanted: float) -> float:
        return round(max(self.fine, 0.01 * wanted), 4)

    @staticmethod
    def is_set(o) -> float | None:
        return o.v_set

    def shows(self, value: float) -> str:
        return f"{value:g} V and {self.amps:g} A"

    def is_at(self, o, value: float) -> bool:
        """At `value`, and with its current limit."""
        return self.near(o.v_set, value) and o.i_set is not None and abs(o.i_set - self.amps) <= max(0.011, 0.01 * self.amps)

    def wants(self, value: float) -> dict:
        return {"ch": self.ch, "amps": self.amps, "value": value}


class LoadInput(SupplyOutput):
    unit = "A"
    fine = 0.002
    met = 0.003

    def set(self, c, value: float, mode: str = "CC"):
        return c.apply_load(mode=mode, level=value).output

    def switch(self, c, on: bool, seen=None, **kw):
        if on:
            self.must_be_within(seen)
            kw.update(expected_mode=seen.mode, expect_level=seen.level)
        return c.apply_load(on=on, **kw).output

    def must_be_within(self, seen) -> None:
        if seen.mode != "CC" or seen.level is None or not 0 <= seen.level <= MOST["A"]:
            raise Stop(f"{self.ch} is set to {seen.mode} {seen.level}, and it is switched on in CC at no more than "
                       f"{MOST['A']:g} A only")

    @staticmethod
    def is_set(o) -> float | None:
        return o.level

    def shows(self, value: float) -> str:
        return f"{value:g} A in CC"

    def is_at(self, o, value: float) -> bool:
        return o.mode == "CC" and self.near(o.level, value)


def thing_of(wants: dict) -> SupplyOutput:
    return (LoadInput if wants["ch"] == "input" else SupplyOutput)(wants["ch"], wants["amps"])


def coupled_or_timed(model: str, c) -> list[str]:
    """Why an output could come on at something else than what it is set to, by what the supply says itself: twice in a
    row, so that one wrong reply does not decide it."""
    if (w := WORD.get(model)) is None:
        return []
    word, before, tries = int(c.query(w.query), 16), None, 1
    while before is None or (word ^ before) & (w.coupling | w.timers):
        if (tries := tries + 1) > 6:
            return ["it says something else about its mode and its timers each time"]
        word, before = int(c.query(w.query), 16), word
    return [f"it does not say that its outputs are independent (status word 0x{word:04X})"] * (
        word & w.coupling != w.independent) + [
        f"it says that a timer is on, which changes its settings by itself (status word 0x{word:04X})"] * bool(word & w.timers)


def switched_on(it: SupplyOutput, model: str, c, value: float | None = None, seen=None, **kw):
    """Every ON of this test, but that of the desktop app and that of CH3: at `value`, or at what was `seen` last."""
    if seen is None:
        seen = it.set(c, value)
    if bad := coupled_or_timed(model, c):
        raise Stop("not switched on: " + "; ".join(bad))
    return it.switch(c, True, seen, **kw)


# ---- the bench ---------------------------------------------------------------------------------------------------
class Bench:
    id = "dut"

    def __init__(self, folder: Path, model: str, at: str, person: Person, amps: float | None = None,
                 volts: float = 3.3) -> None:
        from metrideck.drivers.loader import REGISTRY
        from metrideck.outputs.profile import compiled

        self.folder, self.model, self.at, self.person = folder, model, at, person
        self.profile = REGISTRY.get(model).profile
        self.commands = compiled(self.profile)
        self.load = self.commands.kind == "load"
        self.ch = "input" if self.load else self.profile.channels[0]
        amps = amps or (0.05 if self.load else 0.1)
        self.it = (LoadInput if self.load else SupplyOutput)(self.ch, amps)
        self.hi, self.lo = (amps, round(0.6 * amps, 4)) if self.load else (volts, round(volts - 0.3, 3))
        self.off_command = self.commands.switch_command(self.ch, False)
        self.on_command = self.commands.switch_command(self.ch, True)
        self.state_query = self.commands.state_query(self.ch)
        self.word = WORD.get(model)
        self.source: bool | None = False        # something can feed the load
        self.source_on = False                  # and it was asked to be switched on
        self.switches = False                   # one of the chosen steps switches
        self.touched = False                    # something else than a question may have gone out
        self.ending = False                     # it is switching everything off: Ctrl-C does not get in between
        self.results: list[dict] = []
        self.now: dict = {}
        self.untested: list[str] = []
        self.host: subprocess.Popen | None = None
        self.endpoint = None                    # where that service answers; None while it does not
        self.others: list[subprocess.Popen] = []
        self.clients: list = []
        self.serial = self.profile.connection == "serial"
        self.simulated = [at] if self.serial and person.sim is not None else []
        os.environ["METRIDECK_SERVICE_DIR"] = str(folder / "service")
        os.environ["METRIDECK_INSTRUMENTS"] = str(folder / "instruments.json")
        os.environ["METRIDECK_DESK_CONFIG"] = str(folder / "desk.json")
        os.environ.pop("METRIDECK_SERVICE_EXTRA_ARGS", None)
        (folder / "service").mkdir(parents=True, exist_ok=True)
        entry = {"id": self.id, "model": model, "port" if self.serial else "address": "COM99" if self.simulated else at}
        (folder / "instruments.json").write_text(json.dumps({"format": 1, "instruments": [entry]}, indent=2), "utf-8")

    # what happened, on the wire
    def mark(self) -> int:
        try:
            return (self.folder / "wire.jsonl").stat().st_size
        except FileNotFoundError:
            return 0

    def wire(self, mark: int = 0) -> list[dict]:
        path = self.folder / "wire.jsonl"
        if not path.exists():
            return []
        with path.open("rb") as f:
            f.seek(mark)
            lines = f.read().decode("utf-8").split("\n")
        return [json.loads(line) for line in lines[:-1]]

    def sent(self, cmd: str, mark: int, tried: bool = False) -> list[dict]:
        """Each time `cmd` went out. `tried`: also where that failed (it may have arrived)."""
        return [e for e in self.wire(mark) if e["kind"] == "write" and e["cmd"] == cmd and (tried or "error" not in e)]

    def says(self, wire: list[dict]) -> list[tuple[float, bool]]:
        """What it reported about its output: when it was asked, and whether it is on. (Other bits of a status word
        change too, with current limiting for one.)"""
        got = []
        for e in wire:
            if e["kind"] == "query" and e["cmd"] == self.state_query and "reply" in e:
                with contextlib.suppress(Exception):    # (garbled)
                    got.append((e["at"], self.commands.parse_state(self.ch, e["reply"])))
        return got

    def reports_since(self, cmd: str, mark: int) -> list[bool]:
        """What it reported about its output after `cmd` had last gone out."""
        wire = self.wire(mark)
        return [on for _at, on in self.says(wire[max(k for k, e in enumerate(wire) if e.get("cmd") == cmd):])]

    def went_through_off(self, mark: int) -> bool:
        """OFF went out, and it said that it is off; then all the rest was written; then ON went out, and it said that it is
        on. (A level that is already right is not written.)"""
        wire, off, on, rest = self.wire(mark), [], [], []
        for k, e in enumerate(wire):
            if e["kind"] == "write" and (e["cmd"] != self.off_command or "error" not in e):
                (off if e["cmd"] == self.off_command else on if e["cmd"] == self.on_command else rest).append(k)
        if not (off and on and rest and off[0] < rest[0] and rest[-1] < on[0]):
            return False
        before = [said for _at, said in self.says(wire[off[0]:on[0]])]
        return False in [said for _at, said in self.says(wire[off[0]:rest[0]])] and True not in before[before.index(False):] \
            and [said for _at, said in self.says(wire[on[-1]:])][-1:] == [True]

    def wait_for(self, what, timeout: float, every: float = 0.05):
        end = now() + timeout
        while now() < end:
            if got := what():
                return got
            time.sleep(every)
        return None

    # the service and programs
    def start(self) -> None:
        from metrideck.service.endpoint import read_endpoint

        self.endpoint = None
        self.host = subprocess.Popen([sys.executable, str(HERE), "serve", str(self.folder), *self.simulated], **APART)
        self.endpoint = self.wait_for(lambda: (ep := read_endpoint()) and ep.pid == self.host.pid and ep, 30)
        if not self.endpoint:
            raise Stop("the service did not start: see service/service.log in the results folder")

    def kill_service(self) -> None:
        self.host.kill()
        self.host.wait(10)

    def client(self, name: str = "bench", **kw):
        from metrideck.outputs.client import OutputClient

        class Client(OutputClient):
            """Where something goes wrong it is dropped, as if this script had crashed: its end is not waited for, which a
            service that hangs would not answer, and does not take the place of what went wrong (a Ctrl-C)."""
            def __exit__(self, exc_type, *more) -> None:
                if exc_type is not None:
                    self.abort()
                super().__exit__(exc_type, *more)

        c = Client.connect(self.endpoint, self.id, name=name, **{"deadline_s": 40, **kw})
        self.clients.append(c)
        return c

    def drop_clients(self) -> None:
        """Whatever a step that went wrong left open."""
        clients, self.clients = self.clients, []
        for c in clients:
            with contextlib.suppress(Exception):
                c.abort()

    def script(self, value: float) -> subprocess.Popen:
        """Another process that has switched it on."""
        wants = json.dumps({"model": self.model, **self.it.wants(value)})
        p = subprocess.Popen([sys.executable, str(HERE), "program", self.id, wants], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, **APART)
        self.others.append(p)
        if (said := p.stdout.readline().strip()) != "on":
            raise Stop(f"the test script could not switch it on: {said}")
        return p

    # what comes out
    def begin(self, name: str, title: str) -> None:
        self.now = {"step": name, "title": title, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": [], "found": {}}
        self.results.append(self.now)

    def check(self, what: str, ok: bool | None, detail="") -> bool | None:
        """`ok` None: it could not be told."""
        self.now["checks"].append({"what": what, "ok": ok, "detail": detail if isinstance(detail, (int, float, list,
                                                                                                    dict)) else str(detail)})
        say(f"     {'ok  ' if ok else 'FAIL' if ok is False else '?   '} {what}{f': {detail}' if detail != '' else ''}")
        return ok

    def must(self, what: str, ok: bool | None, why: str, detail="") -> None:
        """A check without which nothing goes on: anything but a clear yes ends the test."""
        if self.check(what, ok, detail) is not True:
            raise Stop(why)

    def found(self, what: str, value) -> None:
        self.now["found"][what] = value
        say(f"     .... {what}: {value}")

    def not_tested(self, what: str) -> None:
        self.untested.append(what)
        self.found("not tested", what)

    def save(self) -> None:
        (self.folder / "results.json").write_text(json.dumps(self.results, indent=2, default=str), "utf-8")

    # what the instrument itself shows: the checks that do not depend on what it reports
    def truth(self, ch: str | None = None) -> bool:
        return self.person.sim.sim.is_on(ch or self.ch)

    def must_see_on(self, why: str = "", ch: str | None = None) -> None:
        ch = ch or self.ch
        got = self.person.ask(f"Look at the instrument{self.meter}: is {ch} ON? {why}".rstrip(),
                              lambda: self.truth(ch))
        self.must(f"the person sees {ch} ON", got, f"{ch} is not seen to be ON where it has to be: what the instrument "
                  "reports is not what is to be seen, and all the rest rests on that")

    def must_see_off(self, ch: str | None = None) -> None:
        """A person's word: MetriDeck is told that `ch` is off, and anything goes on again, only after a clear yes."""
        ch = ch or self.ch
        got = self.person.ask(f"Look at the instrument{self.meter}: is {ch} OFF?", lambda: not self.truth(ch))
        self.must(f"the person sees {ch} OFF", got, f"{ch} is ON where it has to be off" if got is False
                  else f"nobody can say that {ch} is off, and nothing goes on without that")

    # before an ON
    def on(self, c, value: float | None = None, seen=None, **kw):
        return switched_on(self.it, self.model, c, value, seen, **kw)

    def must_not_be_coupled(self, c) -> None:
        if len(self.profile.channels) > 1 and not self.load:
            bad = coupled_or_timed(self.model, c)
            self.must("it says itself that it is independent, and that no timer is on", not bad, "; ".join(bad), bad or "")

    def must_be_independent(self, c) -> None:
        """By a person, and by what it says itself: in series an output has twice the voltage."""
        if len(self.profile.channels) < 2 or self.load:
            return
        got = self.person.ask("Look at the supply: is it in INDEPENDENT mode (neither its series nor its parallel key is lit), "
                              "and is no timer on?", lambda: not coupled_or_timed(self.model, c))
        self.must("the person sees that it is independent, and that no timer is on", got,
                  "its outputs may not be independent, or a timer may be on, and nothing goes on without that")
        self.must_not_be_coupled(c)

    @property
    def meter(self) -> str:
        return "" if self.load else " (and the multimeter)"

    @property
    def locked(self) -> str:
        return (" (while it is controlled its keys may be locked: Shift, then Display, unlocks them)" if self.load else
                " (while it is controlled its keys may be locked: unlock them first)")

    @property
    def by_hand(self) -> str:
        return (f"{'Switch the source OFF NOW. Then switch' if self.source_on else 'Switch'} it OFF at the instrument itself"
                f"{'' if self.source_on else ' NOW'}{self.locked}. If that does nothing: its mains switch.")

    def must_be_at_hand(self, what: str) -> None:
        """Asked while it is still off: soon MetriDeck cannot switch it off."""
        got = self.person.ask(f"{what} From then on only you can switch {self.ch} off, at the instrument{self.locked}"
                              f"{' or at its source' if self.source_on else ''}, until you are told that it is off. If this "
                              "window closes or says nothing for a minute, switch it off there. "
                              "Are you at its OFF key and its mains switch now?")
        self.must("somebody can switch it off by hand", got, "with nobody at the instrument it is not cut off from MetriDeck")

    # everything off, and what has to be so before anything goes on
    def off(self, c) -> None:
        o = self.it.switch(c, False)
        if o.state != "off":
            raise Stop(f"OFF was not confirmed: {o}")

    def after_safe_state(self, c, stop) -> None:
        """Rearm it, once every output is off: confirmed, and seen."""
        if failed := [r for r in stop.results if r.outcome == "failed"]:
            raise Stop("; ".join(f"{r.channel} may still be ON: {r.detail}" for r in failed))
        for r in stop.results:
            self.must_see_off(r.channel)
        for r in stop.results:
            if r.outcome == "unconfirmed":
                c.acknowledge_off(r.channel)
        c.rearm(stop.revision)

    def recover(self) -> None:
        """After a step that went wrong somewhere: everything off, as before the first one, or nothing else is done."""
        stop, wrong = self.everything_off()
        if stop is None:
            raise Stop(f"and switching everything off after that failed too: {'; '.join(wrong)}")
        with self.client("bench recovery") as c:
            self.after_safe_state(c, stop)

    def not_ready(self) -> list[str]:
        """What is not as it has to be before a step."""
        with self.client("bench check") as c:
            view = c.status(measure=False)
            bad = [f"{o.channel} is {o.state.upper()}{', and its OFF is still owed' if o.needs_off else ''}"
                   for o in view.outputs
                   if o.needs_off or (o.state != "off" if o.reportable else o.last_command is True)]
            bad += [view.error] if view.error else []
            bad += ["a Safe State holds it"] if view.latched else []
            bad += [f"{view.controller_name} is in control"] if view.controller not in (None, c.session) else []
            bad += coupled_or_timed(self.model, c) if not view.error else []
        return bad

    def must_be_ready(self) -> None:
        for _ in range(3):
            if not (bad := self.not_ready()):
                return
            time.sleep(1)
        raise Stop("before this step: " + "; ".join(bad))

    def must_only_have_switched_on(self, may: set[str], mark: int) -> None:
        """Of each step by itself: what a later one may do is no excuse."""
        stray = [ch for ch in self.commands.outputs if ch not in may
                 and self.sent(self.commands.switch_command(ch, True), mark, tried=True)]
        if stray:
            self.must("nothing was switched on but what this step is about", False,
                      f"{', '.join(stray)} was switched on, and that is no part of this step", stray)

    # the end
    def everything_off(self) -> tuple[object, list[str]]:
        """A Safe State. Before anything is shown, asked or saved, whatever went wrong before, and whatever goes wrong
        now: that is returned, never raised."""
        stop, wrong = None, []
        for _ in range(2):
            slow = threading.Timer(SILENT_S, say, (f"\n  !! MetriDeck is still trying to switch everything off.\n  {self.by_hand}",))
            slow.daemon = True
            with contextlib.suppress(RuntimeError):
                slow.start()
            try:
                self.drop_clients()
                if self.host is None or self.host.poll() is not None or self.endpoint is None:
                    if self.host is not None:
                        self.kill_service()     # (it may be there, and still not be up, or hang)
                    self.start()
                with self.client("bench end") as c:
                    stop = c.safe_state()
                break
            except BaseException as exc:  # noqa: BLE001
                wrong.append(f"{type(exc).__name__}: {exc}")
                if stop is not None:
                    break                       # (only its connection's end went wrong)
                self.endpoint = None            # the next try is with another service
                say(f"\n  !! MetriDeck could not switch everything off ({exc}).\n  {self.by_hand}")
            finally:
                slow.cancel()
        return stop, wrong

    def not_seen_off(self) -> list[str]:
        """The outputs nobody clearly sees off: each one is asked about."""
        left = []
        for ch in self.commands.outputs:
            try:
                got = self.person.ask(f"Look at the instrument{self.meter}: is {ch} OFF now?",
                                      lambda ch=ch: not self.truth(ch))
            except (Exception, KeyboardInterrupt):  # noqa: BLE001 - nobody answered
                got = None
            if got is not True:
                left.append(ch)
        return left

    def the_end(self) -> None:
        """A Safe State, whatever happened, and the person has the last word. Both are results."""
        why = self.now.get("stopped")
        stop, wrong = self.everything_off()
        for p in self.others:
            with contextlib.suppress(Exception):
                p.kill()
        if why:
            say(f"\n  !! {why}")
        self.begin("the_end", "Everything off")
        say(f"\n=== the end: {self.now['title']}")
        for problem in wrong:
            self.check("a try to switch everything off went through", False, problem)
        self.check("a last Safe State went through", stop is not None)
        for r in stop.results if stop is not None else ():
            self.check(f"{r.channel}: OFF {'is confirmed' if r.outcome == 'confirmed' else 'went out'}",
                       r.outcome != "failed", f"{r.outcome} {r.detail or ''}".strip())
        left = self.not_seen_off()
        for ch in self.commands.outputs:
            self.check(f"in the end the person sees {ch} OFF", ch not in left)
        if left:
            with contextlib.suppress(Exception, KeyboardInterrupt):
                self.person.do(f"{', '.join(left)} may still be ON. {self.by_hand}\n     If its cable is out, plug it in after "
                               "that: MetriDeck then tries once more.")
            self.everything_off()
            self.found("off after that", not self.not_seen_off())
        if self.source_on:
            with contextlib.suppress(Exception, KeyboardInterrupt):
                self.person.do("Now switch the source OFF as well, and take it off the load.")
        with contextlib.suppress(Exception, KeyboardInterrupt):
            self.save()                         # (nobody has to answer the last question)
            self.now["note"] = self.person.note()


@contextlib.contextmanager
def one_ctrl_c(b: Bench):
    """The first Ctrl-C ends the test. From then on it is switching everything off, and no further one gets in between."""
    def pressed(_signal, _frame) -> None:
        if not b.ending:
            b.ending = say.ending = True
            raise KeyboardInterrupt
    try:
        before = signal.signal(signal.SIGINT, pressed)
    except ValueError:                          # (not in the main thread)
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


# ---- the steps -----------------------------------------------------------------------------------------------------
class Step(NamedTuple):
    title: str
    fn: Callable[[Bench], None]
    needs: tuple[str, ...]          # the steps that have to have gone well before it, chosen or not
    only: str                       # the output an instrument has to have for it
    on: str                         # what it may switch on: "" for nothing, "main", or an output's name
    looks: bool                     # it sends nothing but questions
    named: bool                     # it runs only if it is named


STEPS: dict[str, Step] = {}
OFF, FIRST = ("off_first",), ("off_first", "first_on")


def step(title: str, *, needs: tuple[str, ...] = FIRST, only: str = "", on: str = "main", looks: bool = False,
         named: bool = False):
    def add(fn):
        STEPS[fn.__name__] = Step(title, fn, needs, only, on, looks, named)
        return fn
    return add


@step("Only looking: does it answer what the profile asks, and does it say what its display shows?", needs=(), on="",
      looks=True)
def look(b: Bench) -> None:
    start = b.mark() if b.touched else 0        # (alone, nothing may have gone out since the service started)
    with b.client() as c:
        view = c.status()
        b.found("identity", view.identity)
        for cmd in b.commands.queries.values():
            if any(ch in cmd for ch in b.profile.switch_only_channels):
                continue                # MetriDeck never asks that: such an output has nothing to say
            mark, replies = b.mark(), []
            try:
                replies = [c.query(cmd) for _ in range(5)]
            except Exception as exc:  # noqa: BLE001 - which one is not answered is the result
                b.check(f"{cmd} is answered", False, str(exc))
                continue
            took = [1000 * (e["end"] - e["at"]) for e in b.wire(mark) if e.get("cmd") == cmd]
            b.found(cmd, {"replies": sorted(set(replies)), "ms": round(statistics.median(took), 1),
                          "slowest_ms": round(max(took), 1)})
        for o in c.status().outputs:
            b.found(f"MetriDeck shows {o.channel}", {k: getattr(o, k) for k in (
                "state", "v_set", "i_set", "v_meas", "i_meas", "p_meas", "mode", "level") if getattr(o, k) is not None})
        wire = b.wire(start)
        failed = [e for e in wire if "error" in e]
        b.check("no exchange failed", not failed, failed[:3])
        b.check("nothing but questions went out", not [e for e in wire if e["kind"] == "write"])
    got = b.check("the display agrees with that",
                  b.person.ask("Does the instrument's display show the same settings and states?"))
    if b.switches and got is not True:
        raise Stop("what it reports may not be what it does, and nothing is switched on without that")


@step("OFF to every output, once, before anything else", needs=(), on="")
def off_first(b: Bench) -> None:
    with b.client() as c:
        for o in c.status().outputs:
            got = c.apply_load(on=False) if b.load else c.apply(o.channel, on=False)
            if o.reportable:
                b.must(f"OFF of {o.channel} is confirmed", got.output.state == "off", f"OFF of {o.channel} is not confirmed",
                       got.output.state)
        for ch in b.commands.outputs:
            b.must_see_off(ch)
        for o in c.view().outputs:
            if o.needs_off:
                c.acknowledge_off(o.channel)    # (it cannot say so itself, and somebody has just seen it)
        b.must_be_independent(c)


@step("Settings while it is off: what comes back, and are limits kept?", needs=OFF, on="")
def settings(b: Bench) -> None:
    with b.client() as c:
        rows = []
        for value in (b.hi, round(0.7106 * b.hi, 4), round(0.3741 * b.hi, 4), b.hi):
            mark = b.mark()
            o = b.it.set(c, value)
            raw = {e["cmd"]: e.get("reply") for e in b.wire(mark) if e["kind"] == "query" and e["cmd"] != b.state_query}
            rows.append({"asked": value, "is": b.it.is_set(o), "its words": raw, "ok": b.it.is_at(o, value)})
        b.found("asked and set", rows)
        b.check(f"each is what was asked for, within {b.it.off_by(b.hi):g} {b.it.unit}",
                all(r["ok"] for r in rows))
        mark = b.mark()
        try:
            c.apply_load(mode="CC", level=1e4) if b.load else c.apply(b.ch, volts=1e4)
            b.check("a setting over the limit is refused", False)
        except ValueError as exc:
            b.check("a setting over the limit is refused", True, str(exc))
        b.check("and nothing was sent for it", not [e for e in b.wire(mark) if e["kind"] == "write"])
        if b.load:
            for mode, level in (("CR", 100.0), ("CV", 5.0), ("CP", 0.1), ("CC", b.hi)):
                o = b.it.set(c, level, mode)
                b.check(f"mode {mode} at {level:g}", o.mode == mode and abs(o.level - level) <= 0.02 * level + 0.01,
                        [o.mode, o.level])
        b.it.set(c, b.hi)
    b.must("the display agrees", b.person.ask(f"Does the display show {b.it.shows(b.hi)} for {b.ch} now?"),
           "what it is set to may not be what it says, and nothing is switched on without that")
    b.must_see_off()


@step("The status report in the supply's own modes (series, parallel), with everything off", needs=OFF, only="CH3", on="")
def tracking(b: Bench) -> None:
    seen, word = {}, b.word
    with b.client() as c:
        for mode, bits in (("series", None), ("parallel", word.parallel), ("independent", word.independent)):
            keys = "neither its Ser nor its Para key is lit then" if mode == "independent" else "its Ser or Para key"
            b.person.do(f"All outputs stay OFF. Set the supply to {mode} mode at its front panel ({keys}).",
                        lambda bits=bits: b.person.sim.couple(word.coupling if bits is None else bits))
            b.must(f"everything stays OFF in {mode} mode", b.person.ask(
                "Is everything still OFF?", lambda: not any(map(b.truth, b.commands.outputs))),
                "something may be on, and nothing goes on after that")
            if mode == "independent":
                b.must_be_independent(c)
            elif b.person.ask(f"Is it in {mode} mode now? (n: this mode is left out)") is not True:
                b.check(f"it says so itself in {mode} mode", None, "left out")
                continue
            view = c.status(measure=False)
            seen[mode] = c.query(word.query)
            says = int(seen[mode], 16) & word.coupling
            b.must(f"in {mode} mode every output that reports itself reads OFF",
                   all(o.state == "off" for o in view.outputs if o.reportable),
                   f"an output reads ON in {mode} mode", {o.channel: o.state for o in view.outputs})
            b.must(f"it says so itself in {mode} mode",
                   says == bits if bits is not None else says not in (word.independent, word.parallel),
                   "what it says of its mode is not its mode, and everything that is switched on relies on that", seen[mode])
        b.found("the status word in each mode", seen)


@step("One ON and one OFF: is what it reports what is to be seen and measured?", needs=OFF)
def first_on(b: Bench) -> None:
    if b.source:
        b.source_on = True
        b.person.do("The load is OFF. Switch the source ON now.")
    with b.client() as c:
        mark = b.mark()
        o = b.on(c, b.hi)
        b.found("reports after ON", b.reports_since(b.on_command, mark))
        b.must("ON is confirmed", o.state == "on", "it was switched on, and does not say so", o.state)
        b.must_see_on()
        if b.load and not b.source:
            b.not_tested("the current of the input, because no source is connected")
        else:
            off_by = round(0.02 * b.hi + b.it.met, 4)
            got = b.person.number("What current does the source show, in A?" if b.load else
                                  f"What does the multimeter show on {b.ch}, in V?", lambda: b.hi)
            why = "nobody can say what comes out" if got is None else "what comes out is not what was set"
            if b.load and got is not None and abs(got) < 0.001:
                why += (": nothing flows. Is the source on? The load draws nothing below its Von setting, and with Von Latch "
                        "off it stops again below that: set Von to 0 V")
            b.must(f"it is {b.hi:g} {b.it.unit}, within {off_by:g} {b.it.unit}",
                   None if got is None else math.isfinite(got) and abs(got - b.hi) <= off_by, why,
                   "no reading" if got is None else got)
        o = c.status().output(b.ch)
        b.found("measured by the instrument", [o.v_meas, o.i_meas, o.p_meas])
        mark = b.mark()
        b.off(c)
        b.found("reports after OFF", b.reports_since(b.off_command, mark))
    b.must_see_off()


@step("Safe State while it is on; nothing goes on until somebody rearms it")
def safe_state(b: Bench) -> None:
    from metrideck.errors import DsoError, SafeStateLatched

    with b.client("script") as c, b.client("somebody") as d:
        b.on(c, b.hi)
        mark, at = b.mark(), now()
        stop = d.safe_state()
        went = b.sent(b.off_command, mark)
        b.found("ms from asking to OFF on the wire", round(1000 * (went[0]["at"] - at)) if went else None)
        b.check(f"{b.ch} is confirmed off", {r.channel: r.outcome for r in stop.results}.get(b.ch) == "confirmed",
                {r.channel: r.outcome for r in stop.results})
        view = d.status()
        b.check("MetriDeck says that a Safe State holds it", view.latched)
        seen, mark, refused = view.output(b.ch), b.mark(), None
        try:
            b.on(c, seen=seen)
        except DsoError as exc:
            refused = exc
        b.check("ON is refused until it is rearmed", isinstance(refused, SafeStateLatched),
                "it was not refused" if refused is None else f"{type(refused).__name__}: {refused}")
        b.check("and nothing was sent for it", not b.sent(b.on_command, mark, tried=True))
        b.after_safe_state(d, stop)
        c.status()
        o = b.on(c, seen=seen, renew=True)
        b.check("after that it can be switched on again", o.state == "on")
        b.off(c)


@step("ON and OFF ten times: is the first report after a switch already right?")
def on_off(b: Bench) -> None:
    late, times, wrong = [], [], 0
    with b.client() as c:
        for _ in range(10):
            for on, cmd in ((True, b.on_command), (False, b.off_command)):
                mark = b.mark()
                o = b.on(c, b.hi) if on else b.it.switch(c, False)
                if o.state != ("on" if on else "off"):
                    raise Stop(f"asked for {'ON' if on else 'OFF'}, and it is {o.state}")
                wire = b.wire(mark)
                at = [k for k, e in enumerate(wire) if e.get("cmd") == cmd]
                after = [e for e in wire[at[-1]:] if e.get("cmd") == b.state_query]
                times.append(round(1000 * (after[0]["end"] - wire[at[-1]]["end"])))
                wrong += len(at) > 1 or [said for _at, said in b.says(after)] != [on] * len(after)
                late.append([("ON" if on else "OFF"), [e.get("reply") for e in after]])
    b.found("ms from a switch to its first report", {"min": min(times), "max": max(times)})
    b.found("reports after each switch", late)
    b.check("every first report was already right, and nothing had to be sent twice", not wrong, f"{wrong} of 20 were not")


@step("A setting changed while it is on")
def live_change(b: Bench) -> None:
    with b.client() as c:
        b.on(c, b.hi)
        o = b.it.set(c, b.lo)
        b.check(f"{b.lo:g} {b.it.unit} is set, and it is still on", o.state == "on" and b.it.near(b.it.is_set(o), b.lo),
                [o.state, b.it.is_set(o)])
        if b.load:
            mark, ohms = b.mark(), round(max(120.0, 4 / b.hi), 1)      # (less than was chosen, from 3.3 V)
            o = c.apply_load(mode="CR", level=ohms).output
            b.check("a change of mode: off, and seen off, then the mode and its level, and on again",
                    o.state == "on" and o.mode == "CR" and abs(o.level - ohms) <= 0.02 * ohms and b.went_through_off(mark),
                    [o.state, o.mode, o.level, *(e["cmd"] for e in b.wire(mark) if e["kind"] == "write")])
        b.off(c)


@step("A preserved() block: settings come back; an OFF in it stays")
def preserved(b: Bench) -> None:
    with b.client() as c:
        b.on(c, b.hi)
        h = c.begin_preserve()
        b.it.set(c, b.lo)
        b.must_not_be_coupled(c)                # (it is switched on again in this, at what it was set to)
        report = c.finish_preserve(h, normal=True)
        o = c.status().output(b.ch)
        b.check(f"{b.hi:g} {b.it.unit} is back, and it is on", o.state == "on" and b.it.near(b.it.is_set(o), b.hi)
                and not report.errors, [o.state, b.it.is_set(o), list(report.errors)])
        h = c.begin_preserve()
        b.off(c)
        report = c.finish_preserve(h, normal=True)
        b.check("an OFF in it stays", c.status().output(b.ch).state == "off", list(report.notes))


@step("A script that ends as it should: what it left on stays on, and anybody may switch it off")
def left_on(b: Bench) -> None:
    c = b.client("first")
    b.on(c, b.hi)
    c.close()
    time.sleep(1)
    with b.client("second") as d:
        o = d.status().output(b.ch)
        b.check("it is still on, and nobody answers for it", o.state == "on" and o.responsible is None,
                [o.state, o.responsible])
        b.off(d)


@step("A script that is killed while its output is on")
def killed(b: Bench) -> None:
    p = b.script(b.hi)
    b.must_see_on()
    mark, at = b.mark(), now()
    p.kill()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 10)
    b.check("OFF went out by itself", bool(went))
    if went:
        b.found("ms from the kill to OFF on the wire", round(1000 * (went[0]["at"] - at)))
    with b.client() as c:
        b.check("it reads OFF", c.status().output(b.ch).state == "off")
    b.must_see_off()


@step("ON is pressed at the front panel, long after an OFF, and right after one")
def front_panel(b: Bench) -> None:
    def press() -> None:
        b.person.sim.sim.press(b.ch, True)

    def is_on() -> bool:                # (what a person sees, in a rehearsal)
        return b.person.sim is not None and b.truth()

    with b.client() as c:
        b.it.must_be_within(b.it.set(c, b.hi))
        b.off(c)
        time.sleep(HOLD_S + 1.5)
        mark = b.mark()
        b.person.do(f"Press ON for {b.ch} at the front panel{b.locked}.", press)
        if not b.wait_for(lambda: c.status(measure=False).output(b.ch).state == "on", 15, 0.5):
            came_on = is_on()
            b.off(c)                    # (first of all: it may be on, and MetriDeck does not know it)
            seen = b.person.ask(f"MetriDeck saw no ON, and has just sent an OFF. Did {b.ch} come ON at the instrument when you "
                                "pressed?", lambda: came_on)
            b.check("MetriDeck sees it on", None if seen is False else False,
                    "the keys do nothing while MetriDeck is connected" if seen is False else "")
            if seen is not False:
                raise Stop("it was or may have been on, and it does not report that")
            return
        b.check("MetriDeck sees it on, and leaves it alone: a person asked for it",
                not b.sent(b.off_command, mark, tried=True))
        b.off(c)
        time.sleep(HOLD_S + 1)
        b.on(c, b.hi)
        say("\n  >> In a moment MetriDeck switches it OFF. As soon as you see OFF, press ON (within 3 seconds), and watch\n"
            f"     whether it goes off again by itself.{b.locked}")
        b.person.ready("Enter when your finger is on the key: ")
        mark = b.mark()
        b.off(c)
        confirmed = b.says(b.wire(mark))[-1][0]
        say("     OFF now: press ON!")
        if b.person.sim is not None:
            press()
        until, came = confirmed + 2 * HOLD_S, None
        while True:
            o = c.status(measure=False).output(b.ch)
            if came is None and o.state == "on":
                came, until = now(), max(until, now() + HOLD_S)     # (so that nobody takes the OFF below for the automatic one)
            if now() >= until:
                break                       # (the last thing is a look, not a wait)
            time.sleep(0.15)
        came_on, over = is_on(), now()
        with contextlib.suppress(Exception):
            b.it.switch(c, False)       # before anything is asked: it may be on, whatever it says
        wire = [e for e in b.wire(mark) if confirmed < e["at"] < over]
        came = next((at - confirmed for at, on in b.says(wire) if on), None)
        offs = [round(e["at"] - confirmed, 2) for e in wire
                if e["kind"] == "write" and e["cmd"] == b.off_command and "error" not in e]
        b.found("s from the confirmed OFF", {"reads ON": None if came is None else round(came, 2), "OFF again": offs,
                                             "in the end": o.state})
        if came is None:
            b.check("a press right after an OFF: your press was not seen", None)
            seen = b.person.ask(f"MetriDeck saw no ON after its OFF. Did {b.ch} come ON at the instrument?", lambda: came_on)
            agrees = b.check("and the person saw no ON either", None if seen is None else not seen)
        else:
            off = o.state == "off"
            if came < HOLD_S - SEEN_S:
                b.check("a press right after an OFF: it was switched off again by itself", bool(offs) and off,
                        [len(offs), o.state])
            else:
                b.check("a press right after an OFF: it was seen too late to go off again, so nothing is shown of that",
                        False if came > HOLD_S + SEEN_S and (offs or off) else None, [len(offs), o.state])
            seen = b.person.ask("MetriDeck has just sent one more OFF, some seconds after your press. Before that: did it go off "
                                "again by itself, within about a second of your press?", lambda: not came_on)
            agrees = b.check(f"the person saw it {'go off by itself' if off else 'stay on'} too",
                             None if seen is None else seen == off)
        if agrees is False:
            raise Stop("what it reports is not what was to be seen")
        b.off(c)
    b.must_see_off()


@step("The service is killed while an output is on, and started again")
def service_killed(b: Bench) -> None:
    b.must_be_at_hand(f"In this step MetriDeck's service is killed while {b.ch} is on.")
    c = b.client()
    b.on(c, b.hi)
    b.kill_service()
    c.abort()
    b.must_see_on("(It should be: with no service running, nothing can switch it off.)")
    mark, at = b.mark(), now()
    b.start()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 30)
    b.check("the new service switched it off by itself", bool(went))
    if went:
        b.found("s from the new service's start to OFF", round(went[0]["at"] - at, 1))
    time.sleep(1)
    with b.client() as d:
        b.check("it reads OFF", d.status().output(b.ch).state == "off")
    b.must_see_off()


@step("The cable is pulled while an output is on, its script gives up meanwhile, and the cable is plugged in again")
def cable(b: Bench) -> None:
    which = f"the cable of {b.at}" if b.serial else "the instrument's network cable"
    b.must_be_at_hand(f"In this step {b.ch} is on while MetriDeck cannot reach the instrument.")
    c = b.client()
    b.on(c, b.hi)
    b.person.do(f"Pull {which}, and nothing else.", lambda: b.person.sim.plug(False))
    at = now()
    view = c.status()
    b.found("s until MetriDeck noticed", round(now() - at, 1))
    o = view.output(b.ch)
    b.check("it does not claim to know the state", o.state == "unknown", [o.state, view.error])
    ended = c.close(clean=False)
    b.check("the script's end says that OFF was not confirmed", any(r.outcome != "confirmed" for r in ended),
            [r.outcome for r in ended])
    b.must_see_on("(It should be: OFF cannot reach it.)")
    mark = b.mark()
    b.person.do(f"Plug {which} in again, and wait until it is connected.", lambda: b.person.sim.plug(True))
    at = now()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 90, 0.25)
    b.check("OFF went out by itself once it could be reached, with nobody asking", bool(went))
    if went:
        b.found("s from the cable to OFF", round(max(0.0, went[0]["at"] - at), 1))
    with b.client("after") as d:
        o = b.wait_for(lambda: (o := d.status(measure=False).output(b.ch)).state != "unknown" and o, 60, 1)
        b.must("MetriDeck reaches it again", bool(o), f"it cannot be reached. {b.by_hand}")
        b.check("it reads OFF, and nothing is owed", o.state == "off" and not o.needs_off, [o.state, o.needs_off])
        if o.state != "off":
            b.off(d)
    b.must_see_off()
    with b.client("again") as d:
        b.must_be_independent(d)                # (nobody asked it for a while)
        b.check("it can be switched on and off again after that", b.on(d, b.hi).state == "on")
        b.off(d)


@step("The desktop app: ON, and closing it while something is on")
def desktop(b: Bench) -> None:
    if b.person.sim is not None:
        b.found("desktop", "not rehearsed: a person has to look at it")
        return
    with b.client() as c:
        b.it.must_be_within(b.it.set(c, b.hi))
    p = subprocess.Popen([sys.executable, "-m", "metrideck.desk"], **APART)
    b.others.append(p)
    shows = b.it.shows(b.hi)
    b.person.do(f"The desktop app opens. Choose the instrument at {b.at} and connect. Change no setting, and switch nothing on "
                "yet.")
    b.must(f"the app shows {shows}", b.person.ask(f"Does it show {shows} for {b.ch}, and that it is off?"),
           "the app does not show what is set")
    with b.client() as c:
        b.must_not_be_coupled(c)
        b.person.do(f"Switch {b.ch} on there.")
        o = c.status().output(b.ch)
        if not b.it.is_at(o, b.hi):
            raise Stop(f"it is not on at what was set: {o}")
        b.it.must_be_within(o)
        b.must_not_be_coupled(c)
        b.must(f"it is on, at {shows}", o.state == "on", "it was switched on there, and does not say so", o.state)
    b.must_see_on()
    b.check("closing the window asks about the output", b.person.ask("Close the window. Does it ask what to do about the "
                                                                     "output that is on? (Choose to switch it off.)"))
    b.check("the app has closed", b.wait_for(lambda: p.poll() is not None, 20) is not None)
    b.must_see_off()


@step("An output that cannot report itself (CH3). Nothing limits its current: this runs only if you name it", only="CH3",
      on="CH3", named=True)
def silent_output(b: Bench) -> None:
    ch = b.profile.switch_only_channels[0]
    why = f"{ch} is not switched on without that"
    b.person.do(f"Take the multimeter's leads off {b.ch}, and put them on {ch}.")
    b.must(f"nothing but a multimeter is on {ch}", b.person.ask(
        f"{ch} is set by hand at the instrument (2.5, 3.3 or 5 V), and gives up to 3.2 A. MetriDeck cannot limit that.\n"
        f"     Look at {ch} now: is nothing connected to {ch} but the multimeter?"), why)
    b.must("and the multimeter does not short it", b.person.ask(
        "Is the multimeter set to VOLTS, with its leads in the sockets for volts? (In a socket for amperes it is a short "
        "circuit.)"), why)
    with b.client() as c:
        b.must_not_be_coupled(c)
        c.apply(ch, on=True)
        b.must_see_on(ch=ch)
        c.apply(ch, on=False)
        o = c.status().output(ch)
        b.check("MetriDeck does not claim that it is off", o.state == "unknown" and o.needs_off, [o.state, o.needs_off])
        b.must_see_off(ch)
        c.acknowledge_off(ch)
        b.check("after a person's word it owes nothing", not c.view().output(ch).needs_off)


# ---- running it ----------------------------------------------------------------------------------------------------
def planned(b: Bench, only: list[str]) -> list[str]:
    """The chosen steps this instrument has something for, each after what it needs."""
    names: list[str] = []
    for name in only or [n for n, s in STEPS.items() if not s.named]:
        if STEPS[name].only and STEPS[name].only not in b.commands.outputs:
            say(f"({name} is left out: this instrument has no {STEPS[name].only})")
            continue
        names += [n for n in (*STEPS[name].needs, name) if n not in names]
    return names


def may_begin(b: Bench) -> bool:
    """What has to be so before anything is sent. Each with a yes of its own: one for all of them is too easily said."""
    if not b.switches:
        b.person.do("Before we start: no other program may talk to the instrument (its vendor's software, another "
                    "MetriDeck). Nothing is switched or set, only read.")
        return True
    say("\nBefore anything is sent, a few questions. If one of them is not a clear yes, nothing is done.\n"
        "Leave this window open while something is on. Ctrl-C ends the test at any time, and switches everything off.")
    questions = []
    if b.load:
        b.source = b.person.ask("Is a source connected to the load's input (anything that can deliver current)?")
        if b.source is None:
            return False
        if b.source:
            questions += ["Is that source OFF now, and can you switch it off by hand at any time?",
                          f"Is it set to 3.3 V, with a current limit of {b.hi + 0.05:g} A?",
                          "Is it connected + to + and - to -?"]
    else:
        questions += [f"Is nothing connected to its outputs but a multimeter on {b.ch}?",
                      "Is the multimeter set to VOLTS (DC), and are its leads in the sockets for volts, not in one for amperes?"]
    questions += ["Can you reach the instrument's own OFF key and its mains switch from where you are?",
                  "Is it so that no other program talks to it (its vendor's software, another MetriDeck)?"]
    return all(b.person.ask(q) is True for q in questions)


def go(b: Bench, names: list[str]) -> None:
    b.begin("start", "MetriDeck's service for this test starts")
    b.start()
    b.results.clear()                           # (nothing to tell)
    for i, name in enumerate(names, 1):
        s = STEPS[name]
        b.begin(name, s.title)
        say(f"\n=== {i}/{len(names)} {name}: {s.title}")
        mark = b.mark()
        try:
            if not s.looks:
                b.touched = True
            if s.needs:
                b.must_be_ready()
            s.fn(b)
        except Stop:
            raise
        except Exception as exc:  # noqa: BLE001 - goes into the results; everything goes off, and the next step may run
            b.check("the step ran to its end", False, f"{type(exc).__name__}: {exc}")
            b.now["traceback"] = traceback.format_exc()
            if not s.looks and not b.ending:    # (only looking sends nothing, whatever happens)
                b.recover()
        if b.ending:
            raise KeyboardInterrupt             # it came, and something else was raised in its place
        b.must_only_have_switched_on({"main": {b.ch}, "": set()}.get(s.on, {s.on}), mark)
        b.save()
        if odd := [c["what"] for c in b.now["checks"] if c["ok"] is not True]:
            b.now["note"] = b.person.note()
            if name in FIRST:
                raise Stop("without that nothing else can be tested")
            if name != names[-1] and b.person.ask(f"Not as expected, or not known: {'; '.join(odd)}.\n     Go on with "
                                                  f"{names[i]} all the same?") is not True:
                raise Stop("the person does not go on after that")


def run(b: Bench, only: list[str]) -> int:
    if unknown := [n for n in only if n not in STEPS]:
        print(f"no such step: {', '.join(unknown)}")
        return 2
    say.ending = False
    if not (names := planned(b, only)):
        say("There is nothing to do.")
        return 2
    b.switches = not all(STEPS[n].looks for n in names)
    try:
        begin = may_begin(b)
    except (KeyboardInterrupt, EOFError):
        begin = False
    if not begin:
        say("\n  !! Then nothing is done.")
        return 1
    failed = ""
    with one_ctrl_c(b):
        try:
            try:
                go(b, names)
            except BaseException as exc:  # noqa: BLE001 - whatever it is, it ends with everything off
                failed = f"stopped: {'Ctrl-C' if isinstance(exc, KeyboardInterrupt) else str(exc) or type(exc).__name__}"
                b.now["stopped"] = failed
            b.ending = say.ending = True
        except KeyboardInterrupt:               # right before that. From here on none gets in between any more
            failed = failed or "stopped: Ctrl-C"
        if b.switches:
            try:
                b.the_end()
            except BaseException as exc:  # noqa: BLE001
                failed = f"{failed}; and the end went wrong: {type(exc).__name__}: {exc}".lstrip("; ")
        where = f"Everything is in {b.folder}"
        try:
            b.save()
        except OSError as exc:
            failed = f"{failed}; the results could not be saved: {exc}".lstrip("; ")
            where = f"The results are only here:\n{json.dumps(b.results, default=str)}"
        with contextlib.suppress(Exception):
            b.kill_service()
        bad = [(r["step"], c["what"], c["ok"], c["detail"]) for r in b.results for c in r["checks"] if c["ok"] is not True]
        say(f"\n{len(b.results)} steps, {sum(len(r['checks']) for r in b.results)} checks, {len(bad)} not as expected or not "
            "known")
        for name, what, ok, detail in bad:
            say(f"  {'FAIL' if ok is False else '?   '} {name}: {what}{f' ({detail})' if detail else ''}")
        for what in b.untested:
            say(f"  Not tested: {what}")
        if failed:
            say(f"  {failed}")
        say(where)
    return 1 if bad or failed else 0


def main() -> int:
    from metrideck.drivers.loader import REGISTRY
    from metrideck.outputs.profile import compiled

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="do", required=True)
    for name in ("run", "rehearse"):
        s = sub.add_parser(name)
        s.add_argument("--model", default="siglent-spd3303x" if name == "rehearse" else None, required=name == "run")
        if name == "run":
            s.add_argument("--at", required=True, help="address (LAN) or port (COM5)")
        s.add_argument("--volts", type=float, default=None, help="for a supply (3.3)")
        s.add_argument("--amps", type=float, default=None, help="a supply's current limit (0.1), or what a load draws (0.05)")
        s.add_argument("--only", default="", help="steps, with commas (what they need first is added)")
        s.add_argument("--folder", type=Path, default=None, help="for the results: a new or an empty one")
    sub.add_parser("steps")
    s = sub.add_parser("serve")
    s.add_argument("folder", type=Path)
    s.add_argument("simulated", nargs="?")
    s = sub.add_parser("program")
    s.add_argument("name")
    s.add_argument("wants", type=json.loads)
    a = p.parse_args()
    if a.do == "serve":
        return serve(a.folder, a.simulated)
    if a.do == "program":
        return program(a.name, a.wants)
    if a.do == "steps":
        for name, s in STEPS.items():
            print(f"{name:16} {s.title}{f' [only with {s.only}]' if s.only else ''}"
                  f"{' [after ' + ', '.join(s.needs) + ']' if s.needs else ''}")
        return 0
    try:
        load = compiled(REGISTRY.get(a.model).profile).kind == "load"
    except (AttributeError, ValueError):
        p.error(f"{a.model} is no supply or load that MetriDeck knows")
    if load and a.volts is not None:
        p.error("--volts is for a supply: a load's source is set by hand")
    volts, amps = a.volts if a.volts is not None else 3.3, a.amps
    if not (0.5 <= volts <= MOST["V"] and (amps is None or 0.01 <= amps <= MOST["A"])):
        p.error(f"this test stays between 0.5 and {MOST['V']:g} V, and between 0.01 and {MOST['A']:g} A")
    folder = (a.folder or Path.home() / "metrideck-bench" / time.strftime("%Y-%m-%d_%H%M%S")).resolve()
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        p.error(f"{folder} is no empty folder: the service would go on with what an earlier run left there, and switch")
    folder.mkdir(parents=True, exist_ok=True)
    sim = SimServer(a.model) if a.do == "rehearse" else None
    b = Bench(folder, a.model, sim.address if sim else a.at, Person(sim), amps, volts)
    return run(b, [n for n in a.only.split(",") if n])


if __name__ == "__main__":
    sys.exit(main())
