"""Guided bench test of MetriDeck's output safety on a real supply or load. A person is at the instrument.

    python tools/bench_outputs.py steps                                 what there is
    python tools/bench_outputs.py rehearse [--model siglent-sdl1020x]   all of it on a simulated instrument
    python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50 --only look
    python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50

Everything goes through a real MetriDeck service of its own (own folder, own instrument list: yours are not touched),
which writes down every exchange with its time. Low limits: 3.3 V / 0.1 A, a load at 0.05 A; more than 5 V or 0.5 A is
refused.

* `--only look` sends nothing but questions, also when something goes wrong.
* Any other step switches. Before the first one everything is switched off, and you are asked about each output; before
  the first one that switches on, one ON and OFF is looked at. These steps are added if you do not choose them.
* What you see counts, not what the instrument reports. That an output is off is taken from a clear yes only: with "no"
  or "can't tell" nothing is confirmed, and the test stops.
* It ends with a Safe State and asks you to look at the instrument. That is part of the result.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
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
# the bits of the status word that say how the outputs are coupled (Siglent's manual; not yet seen on one). Only that
# they stay as they were when a person said "independent" is used
MODE_BITS = {"siglent-spd3303x": 0b1100}
now = time.perf_counter             # one clock for all processes of this computer
# a Ctrl-C here is for this script alone: the service has to live to switch everything off
APART = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}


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
    """A script that switches on, says so, and then does nothing until it is killed."""
    from metrideck.outputs.client import OutputClient
    from metrideck.service.endpoint import read_endpoint

    c = OutputClient.connect(read_endpoint(), name, name="bench script", deadline_s=40)
    thing_of(wants).on(c, wants["value"])
    print("on", flush=True)
    time.sleep(600)
    return 0


# ---- a simulated instrument on a TCP port, for rehearsing ------------------------------------------------------
class SimServer:
    """`SimInstrument` behind a socket. It outlives the service, as an instrument does."""

    def __init__(self, model: str) -> None:
        from metrideck.drivers.loader import REGISTRY
        from metrideck.outputs.sim import SimInstrument

        self.sim = SimInstrument(REGISTRY.get(model).profile)
        self.outages = 0                # a connection from before the last one is dead: nothing on it arrives any more
        self.plugged = False
        self.port = 0
        self.plug(True)
        self.address = f"127.0.0.1:{self.port}"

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
class Person:
    """Asks the one at the bench. `sim`: the simulated instrument of a rehearsal, where `sim=` of a question is what is
    done or answered instead."""

    def __init__(self, sim: SimServer | None) -> None:
        self.sim = sim

    def do(self, text: str, sim=None) -> None:
        print(f"\n  >> {text}")
        if self.sim is None:
            input("     Enter when done: ")
        elif sim is not None:
            sim()

    def ask(self, text: str, sim=None) -> bool | None:
        """True, False, or None for "can't tell"."""
        print(f"\n  ?? {text}")
        if self.sim is not None:
            got = sim() if sim is not None else True
            print(f"     (rehearsal: {got})")
            return got
        while True:
            a = input("     y / n / ? (can't tell): ").strip().lower()
            if a in ("y", "n", "?"):
                return {"y": True, "n": False, "?": None}[a]

    def number(self, text: str, sim=None) -> float | None:
        print(f"\n  ?? {text}")
        if self.sim is not None:
            return sim() if sim is not None else None
        while True:
            a = input("     number, or Enter to skip: ").strip().replace(",", ".")
            if not a:
                return None
            with contextlib.suppress(ValueError):
                return float(a)

    def note(self) -> str:
        return "" if self.sim is not None else input("     Anything you noticed? (Enter for nothing) ").strip()


# ---- a supply's output, or a load's input ------------------------------------------------------------------------
class SupplyOutput:
    unit = "V"
    values = 3.3, 3.0

    def __init__(self, ch: str, amps: float) -> None:
        self.ch, self.amps = ch, amps

    def set(self, c, value: float):
        return c.apply(self.ch, volts=value, amps=self.amps).output

    def switch(self, c, on: bool, seen=None, **kw):
        if on:
            kw.update(expect_volts=seen.v_set, expect_amps=seen.i_set)
        return c.apply(self.ch, on=on, **kw).output

    def on(self, c, value: float):
        return self.switch(c, True, self.set(c, value))

    @staticmethod
    def is_set(o) -> float:
        return o.v_set

    def wants(self, value: float) -> dict:
        return {"ch": self.ch, "amps": self.amps, "value": value}


class LoadInput(SupplyOutput):
    unit = "A"
    values = 0.05, 0.03

    def set(self, c, value: float, mode: str = "CC"):
        return c.apply_load(mode=mode, level=value).output

    def switch(self, c, on: bool, seen=None, **kw):
        if on:
            kw.update(expected_mode=seen.mode, expect_level=seen.level)
        return c.apply_load(on=on, **kw).output

    @staticmethod
    def is_set(o) -> float:
        return o.level


def thing_of(wants: dict) -> SupplyOutput:
    return (LoadInput if wants["ch"] == "input" else SupplyOutput)(wants["ch"], wants["amps"])


# ---- the bench ---------------------------------------------------------------------------------------------------
class Stop(Exception):
    """The person, or a result, says that it is not safe or not sensible to go on."""


class Bench:
    id = "dut"

    def __init__(self, folder: Path, model: str, at: str, person: Person, amps: float, volts: float) -> None:
        from metrideck.drivers.loader import REGISTRY
        from metrideck.outputs.profile import compiled

        self.folder, self.model, self.person = folder, model, person
        self.profile = REGISTRY.get(model).profile
        self.commands = compiled(self.profile)
        self.load = self.commands.kind == "load"
        self.ch = "input" if self.load else self.profile.channels[0]
        self.it = (LoadInput if self.load else SupplyOutput)(self.ch, amps)
        if not self.load:
            self.it.values = (volts, round(volts - 0.3, 3))
        self.hi, self.lo = self.it.values
        self.off_command = self.commands.switch_command(self.ch, False)
        self.on_command = self.commands.switch_command(self.ch, True)
        self.state_query = self.commands.state_query(self.ch)
        self.touched = False                    # something else than a question may have gone out
        self.mode: int | None = None            # its mode bits as a person said that it is independent
        self.may_be_on = {self.ch}              # what a step may switch on
        self.results: list[dict] = []
        self.now: dict = {}
        self.host: subprocess.Popen | None = None
        self.others: list[subprocess.Popen] = []
        self.clients: list = []
        serial = self.profile.connection == "serial"
        self.simulated = [at] if serial and person.sim is not None else []
        os.environ["METRIDECK_SERVICE_DIR"] = str(folder / "service")
        os.environ["METRIDECK_INSTRUMENTS"] = str(folder / "instruments.json")
        os.environ["METRIDECK_DESK_CONFIG"] = str(folder / "desk.json")
        os.environ.pop("METRIDECK_SERVICE_EXTRA_ARGS", None)
        (folder / "service").mkdir(parents=True, exist_ok=True)
        entry = {"id": self.id, "model": model, "port" if serial else "address": "COM99" if self.simulated else at}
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

    def sent(self, cmd: str, mark: int) -> list[dict]:
        return [e for e in self.wire(mark) if e["kind"] == "write" and e["cmd"] == cmd]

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

        self.host = subprocess.Popen([sys.executable, str(HERE), "serve", str(self.folder), *self.simulated], **APART)
        ready = self.wait_for(lambda: (ep := read_endpoint()) and ep.pid == self.host.pid and ep, 30)
        if not ready:
            raise Stop("the service did not start: see service/service.log in the results folder")
        self.endpoint = ready

    def kill_service(self) -> None:
        self.host.kill()
        self.host.wait(10)

    def client(self, name: str = "bench", **kw):
        from metrideck.outputs.client import OutputClient

        c = OutputClient.connect(self.endpoint, self.id, name=name, **{"deadline_s": 40, **kw})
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
        p = subprocess.Popen([sys.executable, str(HERE), "program", self.id, json.dumps(self.it.wants(value))],
                             stdout=subprocess.PIPE, text=True, **APART)
        self.others.append(p)
        if p.stdout.readline().strip() != "on":
            raise Stop("the test script could not switch it on")
        return p

    # what comes out
    def begin(self, name: str, title: str) -> None:
        self.now = {"step": name, "title": title, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": [], "found": {}}
        self.results.append(self.now)

    def check(self, what: str, ok: bool | None, detail="") -> bool | None:
        """`ok` None: it could not be told."""
        print(f"     {'ok  ' if ok else 'FAIL' if ok is False else '?   '} {what}{f': {detail}' if detail != '' else ''}")
        self.now["checks"].append({"what": what, "ok": ok, "detail": detail if isinstance(detail, (int, float, list,
                                                                                                    dict)) else str(detail)})
        return ok

    def found(self, what: str, value) -> None:
        print(f"     .... {what}: {value}")
        self.now["found"][what] = value

    def save(self) -> None:
        (self.folder / "results.json").write_text(json.dumps(self.results, indent=2, default=str), "utf-8")

    # what the instrument itself shows: the checks that do not depend on what it reports
    def truth(self, ch: str | None = None) -> bool:
        return self.person.sim.sim.is_on(ch or self.ch)

    def sees_on(self, why: str = "") -> bool | None:
        got = self.person.ask(f"Look at the instrument (and the multimeter): is {self.ch} ON? {why}".rstrip(), self.truth)
        return self.check(f"the person sees {self.ch} ON", got)

    def must_see_off(self, ch: str | None = None) -> None:
        """A person's word: MetriDeck is told that `ch` is off, and anything goes on again, only after a clear yes."""
        ch = ch or self.ch
        got = self.check(f"the person sees {ch} OFF",
                         self.person.ask(f"Look at the instrument (and the multimeter): is {ch} OFF?",
                                         lambda: not self.truth(ch)))
        if got is not True:
            raise Stop(f"{ch} is ON where it has to be off" if got is False
                       else f"nobody can say that {ch} is off, and nothing goes on without that")

    def must_be_independent(self) -> None:
        got = self.person.ask("Look at the supply: is it in INDEPENDENT mode (neither series nor parallel)?")
        if self.check("the person sees independent mode", got) is not True:
            raise Stop("its outputs may be coupled: in series mode the output has twice the voltage")

    # everything off, and what has to be so before anything goes on
    def mode_bits(self, c) -> int:
        mask = MODE_BITS.get(self.model, 0)
        return int(c.query(self.state_query), 16) & mask if mask else 0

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
        try:
            self.drop_clients()
            with self.client("bench recovery") as c:
                self.after_safe_state(c, c.safe_state())
        except Stop:
            raise
        except Exception as exc:  # noqa: BLE001
            raise Stop(f"and switching everything off after that failed too: {type(exc).__name__}: {exc}") from exc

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
            if not view.error and (mode := self.mode_bits(c)) != self.mode:
                bad.append(f"its mode has changed (mode bits {self.mode} at the start, {mode} now): is it still independent?")
        return bad

    def must_be_ready(self) -> None:
        for _ in range(3):
            if not (bad := self.not_ready()):
                return
            time.sleep(1)
        raise Stop("before this step: " + "; ".join(bad))

    # the end
    def the_end(self) -> None:
        """A Safe State, whatever happened, and the person has the last word. Both are results. Never raises."""
        self.begin("the_end", "Everything off")
        print(f"\n=== the end: {self.now['title']}")
        for p in self.others:
            with contextlib.suppress(Exception):
                p.kill()
        stop, problem = None, ""
        for _ in range(2):
            try:
                self.drop_clients()
                if self.host is None or self.host.poll() is not None:
                    self.start()
                with self.client("bench end") as c:
                    stop = c.safe_state()
                break
            except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
                problem = f"{type(exc).__name__}: {exc}"
                if stop is not None:
                    break                       # (only its connection's end went wrong)
        self.check("a last Safe State went through", stop is not None, problem)
        for r in stop.results if stop is not None else ():
            self.check(f"{r.channel}: OFF {'is confirmed' if r.outcome == 'confirmed' else 'went out'}",
                       r.outcome != "failed", f"{r.outcome} {r.detail or ''}".strip())

        def seen(text: str) -> bool | None:
            try:
                return self.person.ask(text, lambda: not any(self.truth(ch) for ch in self.commands.outputs))
            except (Exception, KeyboardInterrupt):  # noqa: BLE001 - nobody answered
                return None
        if self.check("the person sees that everything is off", seen("Look at the instrument: is everything OFF?")) \
                is not True:
            print("\n  !! Switch it off at the front panel NOW, and pull its mains plug if that does nothing.")
            self.found("off by hand after that", seen("Is everything OFF now?"))
        try:
            stray = [ch for ch in self.commands.outputs if ch not in self.may_be_on
                     and self.sent(self.commands.switch_command(ch, True), 0)]
            self.check("nothing was switched on but what this test is about", not stray, ", ".join(stray))
        except Exception as exc:  # noqa: BLE001
            self.check("nothing was switched on but what this test is about", None, repr(exc))


# ---- the steps -----------------------------------------------------------------------------------------------------
class Step(NamedTuple):
    title: str
    fn: Callable[[Bench], None]
    needs: tuple[str, ...]          # the steps that have to have gone well before it, chosen or not
    only: str                       # the output an instrument has to have for it
    looks: bool                     # it sends nothing but questions


STEPS: dict[str, Step] = {}
OFF, FIRST = ("off_first",), ("off_first", "first_on")


def step(title: str, *, needs: tuple[str, ...] = FIRST, only: str = "", looks: bool = False):
    def add(fn):
        STEPS[fn.__name__] = Step(title, fn, needs, only, looks)
        return fn
    return add


@step("Only looking: does it answer what the profile asks, and does it say what its display shows?", needs=(), looks=True)
def look(b: Bench) -> None:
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
        wire = b.wire()
        failed = [e for e in wire if "error" in e]
        b.check("no exchange failed", not failed, failed[:3])
        if not b.touched:
            b.check("nothing but questions went out", not [e for e in wire if e["kind"] == "write"])
    b.check("the display agrees with that", b.person.ask("Does the instrument's display show the same settings and states?"))


@step("OFF to every output, once, before anything else", needs=())
def off_first(b: Bench) -> None:
    with b.client() as c:
        for o in c.status().outputs:
            got = c.apply_load(on=False) if b.load else c.apply(o.channel, on=False)
            if o.reportable and not b.check(f"OFF of {o.channel} is confirmed", got.output.state == "off", got.output.state):
                raise Stop(f"OFF of {o.channel} is not confirmed")
        for ch in b.commands.outputs:
            b.must_see_off(ch)
        for o in c.view().outputs:
            if o.needs_off:
                c.acknowledge_off(o.channel)    # (it cannot say so itself, and somebody has just seen it)
        if len(b.profile.channels) > 1 and not b.load:
            b.must_be_independent()
        b.mode = b.mode_bits(c)
        b.found("mode bits", b.mode)


@step("Settings while it is off: what comes back, and are limits kept?", needs=OFF)
def settings(b: Bench) -> None:
    odd = (0.05, 0.0333, 0.01234, 0.1) if b.load else (3.3, 2.345, 1.2345, 0.5)
    start = b.mark()
    with b.client() as c:
        rows = []
        for value in odd:
            mark = b.mark()
            seen = b.it.is_set(b.it.set(c, value))
            raw = {e["cmd"]: e.get("reply") for e in b.wire(mark) if e["kind"] == "query" and e["cmd"] != b.state_query}
            rows.append({"asked": value, "is": seen, "its words": raw})
        b.found("asked and set", rows)
        b.check("each is within 1 %", all(abs(r["asked"] - r["is"]) <= max(0.011, 0.01 * r["asked"]) for r in rows))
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
    b.check("nothing was switched on for any of that", not b.sent(b.on_command, start))
    b.check("the display agrees", b.person.ask(f"Does the display show {b.hi:g} {b.it.unit} now, and is it still off?"))


@step("One ON and one OFF: do the report, the instrument and the multimeter agree?", needs=OFF)
def first_on(b: Bench) -> None:
    with b.client() as c:
        mark = b.mark()
        o = b.it.on(c, b.hi)
        b.found("reports after ON", b.reports_since(b.on_command, mark))
        if not b.check("ON is confirmed", o.state == "on", o.state) or b.sees_on() is not True:
            raise Stop("what it reports is not what is to be seen, and all the rest rests on that")
        meter = b.person.number("What current does the source show, in A? (no source connected: Enter)" if b.load else
                                f"What does the multimeter show on {b.ch}, in V?", lambda: b.hi)
        if meter is not None and not b.check(f"it is {b.hi:g} {b.it.unit} within 2 %",
                                             abs(meter - b.hi) <= 0.02 * b.hi + 0.01, meter):
            raise Stop("what comes out is not what was set")
        o = c.status().output(b.ch)
        b.found("measured by the instrument", [o.v_meas, o.i_meas, o.p_meas])
        mark = b.mark()
        b.off(c)
        b.found("reports after OFF", b.reports_since(b.off_command, mark))
    b.must_see_off()


@step("ON and OFF ten times: is the first report after a switch already right?")
def on_off(b: Bench) -> None:
    late, times, wrong = [], [], 0
    with b.client() as c:
        for _ in range(10):
            for on, cmd in ((True, b.on_command), (False, b.off_command)):
                mark = b.mark()
                o = b.it.on(c, b.hi) if on else b.it.switch(c, False)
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
    b.must_see_off()


@step("A setting changed while it is on")
def live_change(b: Bench) -> None:
    with b.client() as c:
        b.it.on(c, b.hi)
        o = b.it.set(c, b.lo)
        b.check(f"{b.lo:g} {b.it.unit} is set, and it is still on", o.state == "on" and abs(b.it.is_set(o) - b.lo) < 0.011,
                [o.state, b.it.is_set(o)])
        if b.load:
            mark = b.mark()
            o = c.apply_load(mode="CR", level=100.0).output
            b.check("a change of mode switched it off, changed it, and on again", o.state == "on" and o.mode == "CR"
                    and bool(b.sent(b.off_command, mark)) and bool(b.sent(b.on_command, mark)), [o.state, o.mode])
        b.off(c)
    b.must_see_off()


@step("A script that is killed while its output is on")
def killed(b: Bench) -> None:
    p = b.script(b.hi)
    b.sees_on()
    mark, at = b.mark(), now()
    p.kill()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 10)
    b.check("OFF went out by itself", bool(went))
    if went:
        b.found("ms from the kill to OFF on the wire", round(1000 * (went[0]["at"] - at)))
    with b.client() as c:
        b.check("it reads OFF", c.status().output(b.ch).state == "off")
    b.must_see_off()


@step("A script that ends as it should: what it left on stays on, and anybody may switch it off")
def left_on(b: Bench) -> None:
    c = b.client("first")
    b.it.on(c, b.hi)
    c.close()
    time.sleep(1)
    with b.client("second") as d:
        o = d.status().output(b.ch)
        b.check("it is still on, and nobody answers for it", o.state == "on" and o.responsible is None,
                [o.state, o.responsible])
        b.off(d)
    b.must_see_off()


@step("The service is killed while an output is on, and started again")
def service_killed(b: Bench) -> None:
    c = b.client()
    b.it.on(c, b.hi)
    b.kill_service()
    c.abort()
    b.sees_on("(It should be: with no service running, nothing can switch it off.)")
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
    c = b.client()
    b.it.on(c, b.hi)
    b.person.do(f"Pull the instrument's {'USB' if b.profile.connection == 'serial' else 'LAN (or USB)'} cable. Leave its "
                "mains on.", lambda: b.person.sim.plug(False))
    at = now()
    view = c.status()
    b.found("s until MetriDeck noticed", round(now() - at, 1))
    o = view.output(b.ch)
    b.check("it does not claim to know the state", o.state == "unknown", [o.state, view.error])
    ended = c.close(clean=False)
    b.check("the script's end says that OFF was not confirmed", any(r.outcome != "confirmed" for r in ended),
            [r.outcome for r in ended])
    b.sees_on("(It should be: OFF cannot reach it.)")
    mark = b.mark()
    b.person.do("Plug the cable in again, and wait until its lamp is lit.", lambda: b.person.sim.plug(True))
    at = now()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 90, 0.25)
    b.check("OFF went out by itself once it could be reached, with nobody asking", bool(went))
    if went:
        b.found("s from the cable to OFF", round(max(0.0, went[0]["at"] - at), 1))
    with b.client("after") as d:
        o = b.wait_for(lambda: (o := d.status(measure=False).output(b.ch)).state != "unknown" and o, 60, 1)
        if not b.check("MetriDeck reaches it again", bool(o)):
            raise Stop("it cannot be reached: switch it off by hand, and power it off and on")
        b.check("it reads OFF, and nothing is owed", o.state == "off" and not o.needs_off, [o.state, o.needs_off])
        if o.state != "off":
            b.off(d)
    b.must_see_off()
    with b.client("again") as d:
        b.check("it can be switched on and off again after that", b.it.on(d, b.hi).state == "on")
        b.off(d)
    b.must_see_off()


@step("ON is pressed at the front panel, long after an OFF, and right after one")
def front_panel(b: Bench) -> None:
    press = lambda: b.person.sim.sim.press(b.ch, True)  # noqa: E731
    with b.client() as c:
        b.it.set(c, b.hi)
        b.off(c)
        time.sleep(HOLD_S + 1.5)
        mark = b.mark()
        b.person.do(f"Press ON for {b.ch} at the front panel (if the keys are locked: unlock them first).", press)
        if not b.wait_for(lambda: c.status(measure=False).output(b.ch).state == "on", 15, 0.5):
            seen = b.person.ask(f"MetriDeck does not see an ON. Is {b.ch} ON at the instrument?", b.truth)
            b.check("MetriDeck sees it on", None if seen is False else False,
                    "the keys do nothing while MetriDeck is connected" if seen is False else "")
            if seen is not False:
                raise Stop("it is or may be on, and it does not report that")
            return
        b.check("MetriDeck sees it on, and leaves it alone: a person asked for it", not b.sent(b.off_command, mark))
        b.off(c)
        b.must_see_off()
        time.sleep(HOLD_S + 1)
        b.it.on(c, b.hi)
        print("\n  >> In a moment MetriDeck switches it OFF. As soon as you see OFF, press ON (within 3 seconds).")
        if b.person.sim is None:
            input("     Enter when your finger is on the key: ")
        mark = b.mark()
        b.off(c)
        confirmed = b.says(b.wire(mark))[-1][0]
        print("     OFF now: press ON!")
        if b.person.sim is not None:
            press()
        while now() - confirmed < 2 * HOLD_S:
            c.status(measure=False)
            time.sleep(0.15)
        o = c.status(measure=False).output(b.ch)
        wire = [e for e in b.wire(mark) if e["at"] > confirmed]
        came = next((at - confirmed for at, on in b.says(wire) if on), None)
        offs = [round(e["at"] - confirmed, 2) for e in wire if e["kind"] == "write" and e["cmd"] == b.off_command]
        b.found("s from the confirmed OFF", {"reads ON": None if came is None else round(came, 2), "OFF again": offs,
                                             "in the end": o.state})
        if came is None:
            b.check("a press right after an OFF: your press was not seen", None)
        elif came < HOLD_S - SEEN_S:
            b.check("a press right after an OFF: it was switched off again by itself", bool(offs) and o.state == "off",
                    [len(offs), o.state])
        elif came > HOLD_S + SEEN_S:
            b.check("a press well after an OFF: it was left on", not offs and o.state == "on", [len(offs), o.state])
        else:
            b.check("a press about 3 s after an OFF: either would be right, so nothing is shown by it", None)
        b.off(c)
    b.must_see_off()


@step("Safe State while it is on; nothing goes on until somebody rearms it")
def safe_state(b: Bench) -> None:
    from metrideck.errors import DsoError

    with b.client("script") as c, b.client("somebody") as d:
        b.it.on(c, b.hi)
        mark, at = b.mark(), now()
        stop = d.safe_state()
        went = b.sent(b.off_command, mark)
        b.found("ms from asking to OFF on the wire", round(1000 * (went[0]["at"] - at)) if went else None)
        b.check(f"{b.ch} is confirmed off", {r.channel: r.outcome for r in stop.results}.get(b.ch) == "confirmed",
                {r.channel: r.outcome for r in stop.results})
        seen = d.status().output(b.ch)
        mark = b.mark()
        try:
            b.it.switch(c, True, seen)
            b.check("ON is refused until it is rearmed", False)
        except DsoError as exc:
            b.check("ON is refused until it is rearmed", True, type(exc).__name__)
        b.check("and nothing was sent for it", not b.sent(b.on_command, mark))
        b.after_safe_state(d, stop)
        c.status()
        o = b.it.switch(c, True, seen, renew=True)
        b.check("after that it can be switched on again", o.state == "on")
        b.off(c)
    b.must_see_off()


@step("A preserved() block: settings come back; an OFF in it stays")
def preserved(b: Bench) -> None:
    with b.client() as c:
        b.it.on(c, b.hi)
        h = c.begin_preserve()
        b.it.set(c, b.lo)
        report = c.finish_preserve(h, normal=True)
        o = c.status().output(b.ch)
        b.check(f"{b.hi:g} {b.it.unit} is back, and it is on", o.state == "on" and abs(b.it.is_set(o) - b.hi) < 0.011
                and not report.errors, [o.state, b.it.is_set(o), list(report.errors)])
        h = c.begin_preserve()
        b.off(c)
        report = c.finish_preserve(h, normal=True)
        b.check("an OFF in it stays", c.status().output(b.ch).state == "off", list(report.notes))
    b.must_see_off()


@step("An output that cannot report itself (CH3)", only="CH3")
def silent_output(b: Bench) -> None:
    ch = b.profile.switch_only_channels[0]
    if b.check(f"nothing but a multimeter is on {ch}",
               b.person.ask(f"{ch} is set at the front panel (2.5, 3.3 or 5 V). Have you taken off whatever was connected "
                            "to it but the multimeter?")) is not True:
        return
    b.may_be_on.add(ch)
    with b.client() as c:
        c.apply(ch, on=True)
        b.check(f"the person sees {ch} ON", b.person.ask(f"Look at the instrument (and the multimeter): is {ch} ON?",
                                                         lambda: b.truth(ch)))
        c.apply(ch, on=False)
        o = c.status().output(ch)
        b.check("MetriDeck does not claim that it is off", o.state == "unknown" and o.needs_off, [o.state, o.needs_off])
        b.must_see_off(ch)
        c.acknowledge_off(ch)
        b.check("after a person's word it owes nothing", not c.view().output(ch).needs_off)


@step("The status report in the supply's own modes (series, parallel), with everything off", needs=OFF, only="CH3")
def tracking(b: Bench) -> None:
    seen = {}
    with b.client() as c:
        for mode in ("series", "parallel"):
            what = f"in {mode} mode every output that reports itself reads OFF"
            if b.person.ask(f"All outputs stay off. Set the supply to {mode} at its front panel. Is it in {mode} mode now? "
                            "(n: this one is left out)") is not True:
                b.check(what, None, "left out")
                continue
            view = c.status(measure=False)
            seen[mode] = {"word": c.query(b.state_query), "mode bits": b.mode_bits(c)}
            b.check(what, all(o.state == "off" for o in view.outputs if o.reportable),
                    {o.channel: o.state for o in view.outputs})
        b.person.do("Set the supply back to independent mode.")
        b.must_be_independent()
        seen["independent"] = {"word": c.query(b.state_query), "mode bits": b.mode_bits(c)}
        b.found("the status word in each mode", seen)
        if not b.check("the mode bits are those of the start again", seen["independent"]["mode bits"] == b.mode, seen):
            raise Stop("it does not report the mode it was in at the start")


@step("The desktop app: ON, and closing it while something is on")
def desktop(b: Bench) -> None:
    if b.person.sim is not None:
        b.found("desktop", "not rehearsed: a person has to look at it")
        return
    p = subprocess.Popen([sys.executable, "-m", "metrideck.desk"], **APART)
    b.others.append(p)
    b.person.do(f"The desktop app opens. Choose {b.id}, connect, set {b.hi:g} {b.it.unit}"
                f"{'' if b.load else f' and {b.it.amps:g} A'}, and switch {b.ch} on there.")
    b.sees_on()
    b.check("closing the window asks about the output", b.person.ask("Close the window. Does it ask what to do about the "
                                                                     "output that is on? (Choose to switch it off.)"))
    b.check("the app has closed", b.wait_for(lambda: p.poll() is not None, 20) is not None)
    b.must_see_off()


# ---- running it ----------------------------------------------------------------------------------------------------
def planned(b: Bench, only: list[str]) -> list[str]:
    """The chosen steps this instrument has something for, each after what it needs."""
    names: list[str] = []
    for name in only or STEPS:
        if STEPS[name].only and STEPS[name].only not in b.commands.outputs:
            print(f"({name} is left out: this instrument has no {STEPS[name].only})")
            continue
        names += [n for n in (*STEPS[name].needs, name) if n not in names]
    return names


def run(b: Bench, only: list[str]) -> int:
    if unknown := [n for n in only if n not in STEPS]:
        print(f"no such step: {', '.join(unknown)}")
        return 2
    names = planned(b, only)
    if all(STEPS[n].looks for n in names):
        b.person.do("Before we start: no other program may talk to the instrument (its vendor's software, another "
                    "MetriDeck). Nothing is switched or set, only read.")
    elif b.person.ask("Before we start, is all of this so?\n"
                      "       - nothing is connected to the outputs but a multimeter (a load: nothing, or a supply at 3.3 V "
                      "/ 0.1 A)\n"
                      "       - you can reach the instrument's own OFF key and its mains switch\n"
                      "       - no other program talks to it (its vendor's software, another MetriDeck)") is not True:
        print("\n  !! Then nothing is done.")
        return 1
    failed = None
    try:
        b.start()
        for i, name in enumerate(names, 1):
            s = STEPS[name]
            print(f"\n=== {i}/{len(names)} {name}: {s.title}")
            b.begin(name, s.title)
            try:
                if not s.looks:
                    b.touched = True
                if s.needs:
                    b.must_be_ready()
                s.fn(b)
            except Stop:
                raise
            except Exception as exc:  # noqa: BLE001 - goes into the results; everything goes off, and the next step runs
                b.check("the step ran to its end", False, f"{type(exc).__name__}: {exc}")
                b.now["traceback"] = traceback.format_exc()
                if not s.looks:                 # (only looking sends nothing, whatever happens)
                    b.recover()
            b.now["note"] = b.person.note()
            b.save()
            if name in FIRST and [c for c in b.now["checks"] if c["ok"] is not True]:
                raise Stop("without that nothing else can be tested")
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - whatever it is, it ends with everything off
        failed = f"stopped: {exc or type(exc).__name__}"
        print(f"\n  !! {failed}")
        if b.now:
            b.now["stopped"] = failed
    finally:
        if b.touched:
            try:
                b.the_end()
            except KeyboardInterrupt:           # (once more, in between)
                b.check("the end was not interrupted", False)
        try:
            b.save()
        except OSError as exc:
            failed = f"{failed or ''} the results could not be saved: {exc}".strip()
            print(json.dumps(b.results, default=str))
        with contextlib.suppress(Exception):
            b.kill_service()
    bad = [(r["step"], c["what"], c["ok"], c["detail"]) for r in b.results for c in r["checks"] if c["ok"] is not True]
    print(f"\n{len(b.results)} steps, {sum(len(r['checks']) for r in b.results)} checks, {len(bad)} not as expected or not "
          "known")
    for name, what, ok, detail in bad:
        print(f"  {'FAIL' if ok is False else '?   '} {name}: {what}{f' ({detail})' if detail else ''}")
    if failed:
        print(f"  {failed}")
    print(f"Everything is in {b.folder}")
    return 1 if bad or failed else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="do", required=True)
    for name in ("run", "rehearse"):
        s = sub.add_parser(name)
        s.add_argument("--model", default="siglent-spd3303x" if name == "rehearse" else None, required=name == "run")
        if name == "run":
            s.add_argument("--at", required=True, help="address (LAN) or port (COM5)")
        s.add_argument("--volts", type=float, default=3.3)
        s.add_argument("--amps", type=float, default=0.1, help="the current limit")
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
    if not (0.5 <= a.volts <= 5.0 and 0 < a.amps <= 0.5):
        p.error("this test stays between 0.5 and 5 V and at or below 0.5 A")
    folder = (a.folder or Path.home() / "metrideck-bench" / time.strftime("%Y-%m-%d_%H%M%S")).resolve()
    if folder.exists() and any(folder.iterdir()):
        p.error(f"{folder} is not empty: the service would go on with what an earlier run left there, and switch")
    folder.mkdir(parents=True, exist_ok=True)
    sim = SimServer(a.model) if a.do == "rehearse" else None
    b = Bench(folder, a.model, sim.address if sim else a.at, Person(sim), a.amps, a.volts)
    return run(b, [n for n in a.only.split(",") if n])


if __name__ == "__main__":
    sys.exit(main())
