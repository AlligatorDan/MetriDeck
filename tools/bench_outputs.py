"""Guided bench test of MetriDeck's output safety on a real supply or load. A person is at the instrument.

    python tools/bench_outputs.py steps                                 what there is
    python tools/bench_outputs.py rehearse [--model siglent-sdl1020x]   all of it on a simulated instrument
    python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50
    python tools/bench_outputs.py run --model owon-spe6103 --at COM5 --only look,off_first,on_off

Everything goes through a real MetriDeck service of its own (own folder, own instrument list: yours are not touched),
which writes down every exchange with its time. Low limits: 3.3 V / 0.1 A, a load at 0.05 A; more than 5 V or 0.5 A is
refused. Whatever happens, it ends with a Safe State and asks you to look at the front panel. (`--only look` sends
nothing but questions, so it does not do that either.)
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
from pathlib import Path

HERE = Path(__file__).resolve()
LATE_S = 3.0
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


def serve(folder: Path) -> int:
    from metrideck.service import app, server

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

    c = OutputClient.connect(read_endpoint(), name, name="bench script")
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
    """Asks the one at the bench. `sim`: what a rehearsal does or answers instead."""

    def __init__(self, sims: dict[str, SimServer] | None) -> None:
        self.sims = sims

    def do(self, text: str, sim=None) -> None:
        print(f"\n  >> {text}")
        if self.sims is None:
            input("     Enter when done: ")
        elif sim is not None:
            sim()

    def ask(self, text: str, sim=None):
        """True, False, or None for "can't tell"."""
        print(f"\n  ?? {text}")
        if self.sims is not None:
            got = sim() if sim is not None else True
            print(f"     (rehearsal: {got})")
            return got
        while True:
            a = input("     y / n / ? : ").strip().lower()
            if a in ("y", "n", "?"):
                return {"y": True, "n": False, "?": None}[a]

    def number(self, text: str, sim=None) -> float | None:
        print(f"\n  ?? {text}")
        if self.sims is not None:
            return sim() if sim is not None else None
        while True:
            a = input("     number, or Enter to skip: ").strip().replace(",", ".")
            if not a:
                return None
            with contextlib.suppress(ValueError):
                return float(a)

    def note(self) -> str:
        return "" if self.sims is not None else input("     Anything you noticed? (Enter for nothing) ").strip()


# ---- a supply's output, or a load's input ------------------------------------------------------------------------
class SupplyOutput:
    unit = "V"
    values, high = (3.3, 3.0), 5.0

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
    values, high = (0.05, 0.03), 0.5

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
    def __init__(self, folder: Path, things: list[tuple[str, str]], person: Person, amps: float, volts: float) -> None:
        from metrideck.drivers.loader import REGISTRY
        from metrideck.outputs.profile import compiled

        self.folder, self.person = folder, person
        self.models = {f"dut{i + 1}": model for i, (model, _at) in enumerate(things)}
        self.id = "dut1"
        reg = REGISTRY.get(things[0][0])
        self.commands = compiled(reg.profile)
        self.profile = reg.profile
        self.load = reg.profile.archetype == "electronic_load"
        self.ch = "input" if self.load else reg.profile.channels[0]
        self.it = (LoadInput if self.load else SupplyOutput)(self.ch, amps)
        if not self.load:
            self.it.values = (volts, round(volts - 0.3, 3))
        self.hi, self.lo = self.it.values
        self.off_command = self.commands.switch_command(self.ch, False)
        self.on_command = self.commands.switch_command(self.ch, True)
        self.state_query = self.commands.state_query(self.ch)
        self.results: list[dict] = []
        self.now: dict = {}
        self.host: subprocess.Popen | None = None
        self.others: list[subprocess.Popen] = []
        os.environ["METRIDECK_SERVICE_DIR"] = str(folder / "service")
        os.environ["METRIDECK_INSTRUMENTS"] = str(folder / "instruments.json")
        os.environ["METRIDECK_DESK_CONFIG"] = str(folder / "desk.json")
        os.environ.pop("METRIDECK_SERVICE_EXTRA_ARGS", None)
        (folder / "service").mkdir(parents=True, exist_ok=True)
        entries = [{"id": name, "model": model, ("port" if REGISTRY.get(model).profile.connection == "serial"
                                                 else "address"): at}
                   for (name, model), (_m, at) in zip(self.models.items(), things)]
        (folder / "instruments.json").write_text(json.dumps({"format": 1, "instruments": entries}, indent=2), "utf-8")

    # what happened, on the wire
    def mark(self) -> int:
        try:
            return (self.folder / "wire.jsonl").stat().st_size
        except FileNotFoundError:
            return 0

    def wire(self, mark: int = 0, name: str | None = None) -> list[dict]:
        path = self.folder / "wire.jsonl"
        if not path.exists():
            return []
        with path.open("rb") as f:
            f.seek(mark)
            lines = f.read().decode("utf-8").split("\n")
        return [e for e in (json.loads(line) for line in lines[:-1]) if e["id"] == (name or self.id)]

    def sent(self, cmd: str, mark: int) -> list[dict]:
        return [e for e in self.wire(mark) if e["kind"] == "write" and e["cmd"] == cmd]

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

        self.host = subprocess.Popen([sys.executable, str(HERE), "serve", str(self.folder)], **APART)
        ready = self.wait_for(lambda: (ep := read_endpoint()) and ep.pid == self.host.pid and ep, 30)
        if not ready:
            raise Stop("the service did not start: see service/service.log in the results folder")
        self.endpoint = ready

    def kill_service(self) -> None:
        self.host.kill()
        self.host.wait(10)

    def client(self, name: str = "bench", instrument: str | None = None, **kw):
        from metrideck.outputs.client import OutputClient

        return OutputClient.connect(self.endpoint, instrument or self.id, name=name, **{"deadline_s": 40, **kw})

    def script(self, value: float) -> subprocess.Popen:
        """Another process that has switched it on."""
        p = subprocess.Popen([sys.executable, str(HERE), "program", self.id, json.dumps(self.it.wants(value))],
                             stdout=subprocess.PIPE, text=True, **APART)
        self.others.append(p)
        if p.stdout.readline().strip() != "on":
            raise Stop("the test script could not switch it on")
        return p

    # what comes out
    def check(self, what: str, ok: bool | None, detail="") -> bool | None:
        print(f"     {'ok  ' if ok else 'FAIL' if ok is False else '?   '} {what}{f': {detail}' if detail != '' else ''}")
        self.now["checks"].append({"what": what, "ok": ok, "detail": detail if isinstance(detail, (int, float, list,
                                                                                                    dict)) else str(detail)})
        return ok

    def found(self, what: str, value) -> None:
        print(f"     .... {what}: {value}")
        self.now["found"][what] = value

    def save(self) -> None:
        (self.folder / "results.json").write_text(json.dumps(self.results, indent=2, default=str), "utf-8")

    # what the instrument itself says or shows
    def truth(self, ch: str | None = None) -> bool:
        return self.person.sims[self.id].sim.is_on(ch or self.ch)

    def shows(self, on: bool, why: str = "", ch: str | None = None) -> None:
        """The one check that does not depend on what the instrument reports."""
        word = "ON" if on else "OFF"
        got = self.person.ask(f"Look at the instrument (and the multimeter): is {ch or self.ch} {word}? {why}".rstrip(),
                              lambda: self.truth(ch) is on)
        self.check(f"the person sees {ch or self.ch} {word}", got)
        if got is False and not on:
            raise Stop(f"{ch or self.ch} is ON where it has to be off: switch it off by hand now")

    def off(self, c) -> None:
        o = self.it.switch(c, False)
        if o.state != "off":
            raise Stop(f"OFF was not confirmed: {o}")

    def everything_off(self) -> None:
        """A Safe State on every instrument; whatever fails, the person has the last word."""
        for p in self.others:
            with contextlib.suppress(Exception):
                p.kill()
        for name, model in self.models.items():
            try:
                if self.host is None or self.host.poll() is not None:
                    self.start()
                with self.client("bench end", name) as c:
                    stop = c.safe_state()
                    print(f"  Safe State on {model}: " + ", ".join(f"{r.channel} {r.outcome}" for r in stop.results))
            except Exception as exc:  # noqa: BLE001
                print(f"  !! Safe State on {model} failed: {exc}")
        left = [ch for ch in self.commands.outputs if self.person.sims and self.truth(ch)]
        if self.person.ask("Look at every instrument of this test: is everything OFF?", lambda: not left) is not True:
            print("\n  !! Switch it off at the front panel NOW, and note which output it was.")


# ---- the steps -----------------------------------------------------------------------------------------------------
STEPS: dict[str, tuple[str, object]] = {}


def step(title: str, *, only: str = ""):
    def add(fn):
        STEPS[fn.__name__] = (title, fn, only)
        return fn
    return add


@step("Only looking: does it answer what the profile asks, and does it say what its display shows?")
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
        b.check("no exchange failed", not [e for e in b.wire() if "error" in e], [e for e in b.wire() if "error" in e][:3])
    b.check("the display agrees with that", b.person.ask("Does the instrument's display show the same settings and states?"))


@step("OFF to every output, once, before anything else")
def off_first(b: Bench) -> None:
    with b.client() as c:
        for o in c.status().outputs:
            if o.reportable:
                got = c.apply_load(on=False) if b.load else c.apply(o.channel, on=False)
                b.check(f"OFF of {o.channel} is confirmed", got.output.state == "off")
            else:
                c.apply(o.channel, on=False)
                b.shows(False, ch=o.channel)
                c.acknowledge_off(o.channel)
    b.shows(False)


@step("Settings while it is off: what comes back, and are limits kept?")
def settings(b: Bench) -> None:
    odd = (0.05, 0.0333, 0.01234, 0.1) if b.load else (3.3, 2.345, 1.2345, 0.5)
    with b.client() as c:
        rows = []
        for value in odd:
            mark = b.mark()
            seen = b.it.is_set(b.it.set(c, value))
            raw = [e["reply"] for e in b.wire(mark) if e["kind"] == "query" and e["cmd"] != b.state_query]
            rows.append({"asked": value, "is": seen, "last replies": raw[-2:]})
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
    b.check("the display agrees", b.person.ask(f"Does the display show {b.hi:g} {b.it.unit} now, and is it still off?"))


@step("ON and OFF ten times: is the first report after a switch already right?")
def on_off(b: Bench) -> None:
    late, times, wrong = [], [], 0
    with b.client() as c:
        for i in range(10):
            for on, cmd in ((True, b.on_command), (False, b.off_command)):
                mark = b.mark()
                o = b.it.on(c, b.hi) if on else b.it.switch(c, False)
                if o.state != ("on" if on else "off"):
                    raise Stop(f"asked for {'ON' if on else 'OFF'}, and it is {o.state}")
                wire = b.wire(mark)
                at = [k for k, e in enumerate(wire) if e.get("cmd") == cmd]
                after = [e for e in wire[at[-1]:] if e.get("cmd") == b.state_query]
                times.append(round(1000 * (after[0]["end"] - wire[at[-1]]["end"])))
                wrong += len(at) > 1 or len({e["reply"] for e in after}) > 1
                late.append([("ON" if on else "OFF"), [e["reply"] for e in after]])
                if i == 0 and on:
                    b.shows(True)
                    if not b.load:
                        got = b.person.number(f"What does the multimeter show on {b.ch}, in V?", lambda: b.hi)
                        if got is not None:
                            b.check(f"it is {b.hi:g} V within 2 %", abs(got - b.hi) <= 0.02 * b.hi + 0.01, got)
                    o = c.status().output(b.ch)
                    b.found("measured by the instrument", [o.v_meas, o.i_meas, o.p_meas])
                if i == 0 and not on:
                    b.shows(False)
    b.found("ms from a switch to its first report", {"min": min(times), "max": max(times)})
    b.found("reports after each switch", late)
    b.check("every first report was already right, and nothing had to be sent twice", not wrong, f"{wrong} of 20 were not")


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


@step("A script that is killed while its output is on")
def killed(b: Bench) -> None:
    p = b.script(b.hi)
    b.shows(True)
    mark, at = b.mark(), now()
    p.kill()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 10)
    b.check("OFF went out by itself", bool(went))
    if went:
        b.found("ms from the kill to OFF on the wire", round(1000 * (went[0]["at"] - at)))
    with b.client() as c:
        b.check("it reads OFF", c.status().output(b.ch).state == "off")
    b.shows(False)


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
    b.shows(False)


@step("The service is killed while an output is on, and started again")
def service_killed(b: Bench) -> None:
    c = b.client()
    b.it.on(c, b.hi)
    b.kill_service()
    c.abort()
    b.shows(True, "(it should be: with no service running, nothing can switch it off)")
    mark, at = b.mark(), now()
    b.start()
    went = b.wait_for(lambda: b.sent(b.off_command, mark), 30)
    b.check("the new service switched it off by itself", bool(went))
    if went:
        b.found("s from the new service's start to OFF", round(went[0]["at"] - at, 1))
    time.sleep(1)
    with b.client() as d:
        b.check("it reads OFF", d.status().output(b.ch).state == "off")
    b.shows(False)


@step("The cable is pulled while an output is on, and its script gives up meanwhile")
def cable(b: Bench) -> None:
    from metrideck.errors import DsoError

    c = b.client()
    b.it.on(c, b.hi)
    plug = lambda there: (lambda: b.person.sims[b.id].plug(there))  # noqa: E731
    b.person.do("Pull the instrument's LAN (or USB) cable. Leave its mains on.", plug(False))
    at = now()
    view = c.status()
    b.found("s until MetriDeck noticed", round(now() - at, 1))
    o = view.output(b.ch)
    b.check("it does not claim to know the state", o.state == "unknown", [o.state, view.error])
    ended = c.close(clean=False)
    b.check("the script's end says that OFF was not confirmed", any(r.outcome != "confirmed" for r in ended),
            [r.outcome for r in ended])
    b.shows(True, "(it should be: OFF cannot reach it)")
    mark = b.mark()
    b.person.do("Plug the cable in again, and wait until its lamp is lit.", plug(True))
    at = now()
    with b.client("after") as d:
        o = b.wait_for(lambda: (o := d.status().output(b.ch)).state != "unknown" and o, 60, 1)
        b.check("MetriDeck reaches it again", bool(o))
        if not o:
            raise Stop("it cannot be reached: switch it off by hand, and power it off and on")
        b.found("s until it could be reached again", round(now() - at, 1))
        time.sleep(4)
        o = d.status().output(b.ch)
        b.check("it is shown as on, and still to be switched off (nothing does that by itself: known issue K24)",
                o.state == "on" and o.needs_off, [o.state, o.needs_off, len(b.sent(b.off_command, mark))])
        mark = b.mark()
        try:
            b.it.set(d, b.lo)
            b.check("nobody else may change its settings until it is off", False)
        except DsoError as exc:
            b.check("nobody else may change its settings until it is off", not [e for e in b.wire(mark)
                                                                                if e["kind"] == "write"], type(exc).__name__)
        b.off(d)
    b.shows(False)


@step("ON is pressed at the front panel, long after an OFF, and right after one")
def front_panel(b: Bench) -> None:
    press = lambda: b.person.sims[b.id].sim.press(b.ch, True)  # noqa: E731
    with b.client() as c:
        b.it.set(c, b.hi)
        b.off(c)
        time.sleep(LATE_S + 1.5)
        mark = b.mark()
        b.person.do(f"Press ON for {b.ch} at the front panel (if the keys are locked: unlock them first).", press)
        o = b.wait_for(lambda: (o := c.status().output(b.ch)).state == "on" and o, 15, 0.5)
        if not b.check("MetriDeck sees it on", bool(o)):
            b.found("front panel", "the keys do nothing while MetriDeck is connected")
            return
        b.check("and leaves it alone: a person asked for it", not b.sent(b.off_command, mark))
        b.off(c)
        b.shows(False)
        time.sleep(LATE_S + 1)
        b.it.on(c, b.hi)
        print("\n  >> In a moment MetriDeck switches it OFF. As soon as you see OFF, press ON (within 3 seconds).")
        if b.person.sims is None:
            input("     Enter when your finger is on the key: ")
        mark, at = b.mark(), now()
        b.off(c)
        print("     OFF now: press ON!")
        if b.person.sims is not None:
            press()
        states = []
        while now() - at < 6:
            states.append((round(now() - at, 1), c.status(measure=False).output(b.ch).state))
            time.sleep(0.15)
        offs = b.sent(b.off_command, mark)
        b.found("states seen", [s for i, s in enumerate(states) if i == 0 or states[i - 1][1] != s[1]])
        b.found("OFF on the wire after s", [round(e["at"] - at, 2) for e in offs])
        o = c.status().output(b.ch)
        b.check("it was switched off again (or your press came after 3 s, and it was left on)",
                len(offs) > 1 and o.state == "off" or o.state == "on", [len(offs), o.state])
        b.off(c)
    b.shows(False)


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
        b.shows(False)
        seen = d.status().output(b.ch)
        mark = b.mark()
        try:
            b.it.switch(c, True, seen)
            b.check("ON is refused until it is rearmed", False)
        except DsoError as exc:
            b.check("ON is refused until it is rearmed", True, type(exc).__name__)
        b.check("and nothing was sent for it", not b.sent(b.on_command, mark))
        for r in stop.results:
            if r.outcome == "unconfirmed":
                b.shows(False, ch=r.channel)
                d.acknowledge_off(r.channel)
        d.rearm(stop.revision)
        c.status()
        o = b.it.switch(c, True, seen, renew=True)
        b.check("after that it can be switched on again", o.state == "on")
        b.off(c)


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
    b.shows(False)


@step("An output that cannot report itself (CH3)", only="CH3")
def silent_output(b: Bench) -> None:
    ch = b.profile.switch_only_channels[0]
    b.person.do(f"{ch} is set at the front panel (2.5, 3.3 or 5 V). Take off whatever is connected to it.")
    with b.client() as c:
        c.apply(ch, on=True)
        b.shows(True, ch=ch)
        c.apply(ch, on=False)
        o = c.status().output(ch)
        b.check("MetriDeck does not claim that it is off", o.state == "unknown" and o.needs_off, [o.state, o.needs_off])
        b.shows(False, ch=ch)
        c.acknowledge_off(ch)
        b.check("after a person's word it owes nothing", not c.view().output(ch).needs_off)


@step("The status report in the instrument's own modes (independent, series, parallel)", only="CH3")
def tracking(b: Bench) -> None:
    seen = {}
    with b.client() as c:
        for mode in ("series", "parallel", "independent"):
            b.person.do(f"All outputs off. Set the supply to {mode} at its front panel (skip: just press Enter).")
            seen[mode] = [c.query(b.state_query), {o.channel: o.state for o in c.status(measure=False).outputs}]
    b.found("status in each mode", seen)
    b.check("all outputs read OFF in each mode", all(s in ("off", "unknown") for _r, st in seen.values()
                                                     for s in st.values()))


@step("The desktop app: ON, and closing it while something is on")
def desktop(b: Bench) -> None:
    if b.person.sims is not None:
        b.found("desktop", "not rehearsed: a person has to look at it")
        return
    p = subprocess.Popen([sys.executable, "-m", "metrideck.desk"], **APART)
    b.person.do(f"The desktop app opens. Choose {b.id}, connect, set {b.hi:g} {b.it.unit}, and switch {b.ch} on there.")
    b.shows(True)
    b.check("closing the window asks about the output", b.person.ask("Close the window. Does it ask what to do about the "
                                                                     "output that is on? (Choose to switch it off.)"))
    b.wait_for(lambda: p.poll() is not None, 20)
    b.shows(False)


# ---- running it ----------------------------------------------------------------------------------------------------
def run(b: Bench, only: list[str]) -> int:
    names = only or list(STEPS)
    if unknown := [n for n in names if n not in STEPS]:
        print(f"no such step: {', '.join(unknown)}")
        return 2
    b.person.do("Before we start:\n"
                "       - nothing is connected to the outputs but a multimeter (a load: nothing, or a supply at 3.3 V / 0.1 A)\n"
                "       - you can reach the instrument's own OFF key and its mains switch\n"
                "       - no other program talks to it (its vendor's software, another MetriDeck)")
    failed = None
    try:
        b.start()
        for i, name in enumerate(names, 1):
            title, fn, where = STEPS[name]
            if where and where not in b.commands.outputs:
                continue
            print(f"\n=== {i}/{len(names)} {name}: {title}")
            b.now = {"step": name, "title": title, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": [], "found": {}}
            b.results.append(b.now)
            try:
                fn(b)
            except Stop:
                raise
            except Exception as exc:  # noqa: BLE001 - goes into the results; the output goes off, and the next step runs
                b.check("the step ran to its end", False, f"{type(exc).__name__}: {exc}")
                b.now["traceback"] = traceback.format_exc()
                with b.client("bench") as c:
                    stop = c.safe_state()
                    for r in stop.results:
                        if r.outcome == "unconfirmed":
                            b.shows(False, ch=r.channel)
                            c.acknowledge_off(r.channel)
                    c.rearm(stop.revision)
                b.shows(False)
            b.now["note"] = b.person.note()
            b.save()
    except (Stop, KeyboardInterrupt, EOFError) as exc:
        failed = f"stopped: {exc or type(exc).__name__}"
        print(f"\n  !! {failed}")
        if b.now:
            b.now["stopped"] = failed
    finally:
        if names != ["look"]:
            b.everything_off()
        b.save()
        with contextlib.suppress(Exception):
            b.kill_service()
    bad = [(r["step"], c["what"], c["detail"]) for r in b.results for c in r["checks"] if c["ok"] is not True]
    print(f"\n{len(b.results)} steps, {sum(len(r['checks']) for r in b.results)} checks, {len(bad)} not as expected")
    for name, what, detail in bad:
        print(f"  {name}: {what} ({detail})")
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
        s.add_argument("--only", default="", help="steps, with commas")
        s.add_argument("--folder", type=Path, default=None)
    sub.add_parser("steps")
    s = sub.add_parser("serve")
    s.add_argument("folder", type=Path)
    s = sub.add_parser("program")
    s.add_argument("name")
    s.add_argument("wants", type=json.loads)
    a = p.parse_args()
    if a.do == "serve":
        return serve(a.folder)
    if a.do == "program":
        return program(a.name, a.wants)
    if a.do == "steps":
        for name, (title, _fn, only) in STEPS.items():
            print(f"{name:16} {title}{f' [only with {only}]' if only else ''}")
        return 0
    if not (0.5 <= a.volts <= 5.0 and 0 < a.amps <= 0.5):
        p.error("this test stays between 0.5 and 5 V and at or below 0.5 A")
    folder = (a.folder or Path.home() / "metrideck-bench" / time.strftime("%Y-%m-%d_%H%M%S")).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    sims = {"dut1": SimServer(a.model)} if a.do == "rehearse" else None
    at = sims["dut1"].address if sims else a.at
    return run(Bench(folder, [(a.model, at)], Person(sims), a.amps, a.volts), [n for n in a.only.split(",") if n])


if __name__ == "__main__":
    sys.exit(main())
