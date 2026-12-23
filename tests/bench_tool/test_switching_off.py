"""Whatever goes wrong, everything is switched off first, and only then anything is shown, asked or saved. A second Ctrl-C
does not get in between. Everything that went wrong on the way is a result (fourteenth review, R4 and R5)."""
from __future__ import annotations

import builtins
import dataclasses
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from .helpers import after_each_step, bad, run


def ctrl_c():
    signal.raise_signal(signal.SIGINT)


def test_ctrl_c_twice_still_switches_off(tool, bench, monkeypatch):
    """The first one while the service is dead and CH1 is on, the second one right after it."""
    b = bench(says={"is CH1 ON": lambda: b.now["step"] == "service_killed" and ctrl_c() or True})
    real = b.start

    def start():
        if b.now["step"] == "service_killed":
            ctrl_c()
        real()
    monkeypatch.setattr(b, "start", start)
    code, results = run(tool, b, "service_killed")
    assert code == 1 and b.sim.on_history("CH1") == [True, False, True, False]
    assert not [w for w in bad(results["the_end"]) if "CH1" in w]


@pytest.mark.parametrize("stalled,ctrl", [(False, True), (True, True), (True, False)])
def test_a_service_that_is_not_up_yet_is_replaced(tool, bench, monkeypatch, stalled, ctrl):
    """S1: it is started again while CH1 is on. It hangs in that, or a Ctrl-C comes meanwhile, or both."""
    b = bench()
    wait, popen, starts = b.wait_for, subprocess.Popen, []

    def started(args, **kw):
        if "serve" in args:
            starts.append(args)
            if stalled and len(starts) == 2:
                args = [sys.executable, "-c", "import time; time.sleep(100)"]
        return popen(args, **kw)

    def waits(what, timeout, every=0.05):
        if len(starts) == 2 and not b.ending:
            timeout = 1
            if ctrl:
                ctrl_c()
        return wait(what, timeout, every)
    monkeypatch.setattr(tool.subprocess, "Popen", started)
    b.wait_for = waits
    code, results = run(tool, b, "service_killed")
    assert code == 1 and len(starts) == 3 and b.sim.on_history("CH1") == [True, False, True, False]
    assert not [w for w in bad(results["the_end"]) if "CH1" in w]


def test_the_person_hears_of_a_try_that_takes_long(tool, bench, monkeypatch, capsys):
    """S1: a service that says nothing is waited for up to 40 s, and somebody at the instrument is faster than that."""
    monkeypatch.setattr(tool, "SILENT_S", 0.5)
    b = bench()
    real, heard = b.client, []

    def client(name="bench", **kw):
        if name == "bench end" and not heard:
            time.sleep(1.5)
            heard.append(capsys.readouterr().out)
        return real(name, **kw)
    b.client = client
    code, _ = run(tool, b, "on_off")
    assert code == 0 and "still trying" in heard[0] and "OFF at the instrument itself NOW" in heard[0]
    assert "still trying" not in capsys.readouterr().out


def test_the_end_is_saved_before_the_last_question(tool, bench):
    """S9: nobody has to answer that one, and a window closed at it takes nothing with it."""
    b, saved = bench(), []
    b.person.note = lambda: saved.append((b.folder / "results.json").read_text("utf-8")) or ""
    code, _ = run(tool, b, "on_off")
    assert code == 0 and "in the end the person sees CH3 OFF" in saved[-1]


def test_so_is_one_that_hangs(tool, bench):
    """S1: CH1 is on, nobody answers for it, and the service says nothing more."""
    from metrideck.errors import ServiceGone

    b = bench()
    real, hangs = b.client, []

    def client(name="bench", **kw):
        if name == "second":
            hangs.append(b.host.pid)
        if b.host.pid in hangs:
            raise ServiceGone("no answer")
        return real(name, **kw)
    b.client = client
    code, _results = run(tool, b, "left_on")
    assert code == 1 and hangs and b.sim.on_history("CH1") == [True, False, True, False]


def test_nor_is_it_waited_for_again_and_again(tool, bench, monkeypatch):
    """T2: it takes the connection and says nothing. The person hears of it as soon as switching off begins, and it is
    replaced after one try."""
    monkeypatch.setattr(tool, "SILENT_S", 0.5)
    b, says, told = bench(), tool.say, []
    real, kill = b.client, b.kill_service
    hangs = socket.create_server(("127.0.0.1", 0))      # (what connects there is never answered)

    def client(name="bench", **kw):
        if name == "second":
            b.endpoint = dataclasses.replace(b.endpoint, port=hangs.getsockname()[1])
        try:
            return real(name, **{"deadline_s": 3.0, **kw})
        except Exception:
            told.append((time.perf_counter(), f"no {name}"))
            raise

    class Heard(tool.Screen):
        def __call__(self, text=""):
            told.append((time.perf_counter(), text))
            says(text)
    monkeypatch.setattr(tool, "say", Heard())
    b.client = client
    b.kill_service = lambda: (told.append((time.perf_counter(), "replaced")), kill())
    with hangs:
        code, _results = run(tool, b, "left_on")
    at = {what: next(t for t, text in told if what in text) for what in ("no second", "still trying", "replaced")}
    assert code == 1 and b.sim.on_history("CH1") == [True, False, True, False]
    assert at["still trying"] - at["no second"] < 1.5 and at["replaced"] - at["no second"] < 4.5


def test_a_connection_is_dropped_where_something_goes_wrong(bench):
    """T1, T2: its end is not waited for, and does not take the place of what went wrong. The service switches off then."""
    b, ends = bench(), []
    b.begin("test", "")
    b.start()
    with pytest.raises(KeyboardInterrupt), b.client() as c:
        b.it.set(c, b.hi)
        b.on(c, b.hi)
        c.close = lambda **kw: ends.append(kw) or []
        raise KeyboardInterrupt
    assert b.wait_for(lambda: not b.sim.is_on("CH1"), 3) and not ends


@pytest.mark.parametrize("step", ["look", "live_change"])
def test_a_ctrl_c_that_was_lost_ends_the_test_all_the_same(tool, bench, step):
    """T1: something else is raised in its place. Nobody is asked whether to go on, and nothing goes on again."""
    from metrideck.errors import ServiceGone

    b, during = bench(says={"Go on with": True}), []
    real = b.client

    def client(name="bench", **kw):
        if b.now["step"] == step:
            during.append(name)
            if len(during) == 1:
                try:
                    ctrl_c()
                except KeyboardInterrupt:
                    raise ServiceGone("the connection was lost as well") from None
        return real(name, **kw)
    b.client = client
    code, results = run(tool, b, *(["look", "first_on"] if step == "look" else [step, "left_on"]))
    assert code == 1 and results[step]["stopped"] == "stopped: Ctrl-C" and list(results)[-2:] == [step, "the_end"]
    assert not [t for t in b.person.asked if "Go on with" in t] and "bench recovery" not in during


def test_the_script_does_not_outlive_the_test(tool, bench):
    """S2: with the test gone (its window was closed), the other end of the script's input is closed."""
    b = bench()
    b.start()
    p = b.script(b.hi)
    assert b.sim.is_on("CH1")
    p.stdin.close()
    assert b.wait_for(lambda: not b.sim.is_on("CH1"), 10) and p.wait(10) != 0


def test_an_error_where_the_end_begins_does_not_keep_it_from_switching_off(tool, bench, monkeypatch):
    b = bench(says={"is CH1 ON": lambda: b.now["step"] == "service_killed" and ctrl_c() or True})
    real = b.begin

    def begin(name, title):
        real(name, title)
        if name == "the_end":
            raise KeyboardInterrupt
    monkeypatch.setattr(b, "begin", begin)
    assert tool.run(b, ["service_killed"]) == 1
    assert b.sim.on_history("CH1") == [True, False, True, False]


def test_nor_does_a_window_that_is_gone(tool, bench, monkeypatch):
    """Nothing can be printed any more: the test stops, and switches off."""
    b = bench()
    real, gone = builtins.print, []

    def shown(*args, **kw):
        if gone:
            raise BrokenPipeError("the window is closed")
        real(*args, **kw)

    def look():
        if b.now["step"] == "service_killed":
            gone.append(True)
        return True
    b.person.says["is CH1 ON"] = look
    monkeypatch.setattr(builtins, "print", shown)
    assert tool.run(b, ["service_killed"]) == 1
    assert b.sim.on_history("CH1") == [True, False, True, False]


@pytest.mark.skipif(os.name != "nt", reason="elsewhere it is a session of its own")
def test_the_service_does_not_go_with_the_window(tool):
    """Windows ends every program of a console that is closed. The service has to live on, and to switch off."""
    who = ("import ctypes; got = (ctypes.c_uint * 64)(); n = ctypes.windll.kernel32.GetConsoleProcessList(got, 64); "
           "print(list(got[:n]))")
    outer = subprocess.CREATE_NEW_CONSOLE       # (these tests may have none)
    script = (f"import subprocess, sys; print(subprocess.run([sys.executable, '-c', {who!r}], creationflags="
              f"{tool.APART['creationflags']}, capture_output=True, text=True).stdout); exec({who!r})")
    info = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW)
    got = subprocess.run([sys.executable, "-c", script], creationflags=outer, startupinfo=info, stdout=subprocess.PIPE, text=True)
    service, window = [set(json.loads(line)) for line in got.stdout.split("\n") if line.strip()]
    assert service and window and not service & window


def test_each_try_that_went_wrong_is_a_result(tool, bench, monkeypatch):
    b = bench()
    real, tries = b.drop_clients, []

    def drop():
        if b.ending and not tries:
            tries.append(True)
            raise RuntimeError("the first try failed")
        real()
    monkeypatch.setattr(b, "drop_clients", drop)
    code, results = run(tool, b, "off_first")
    assert tries and code == 1 and "the first try failed" in json.dumps(results["the_end"]["checks"])


@pytest.mark.parametrize("on", [True, False])
def test_a_service_that_does_not_start_is_a_result_and_the_person_looks(tool, bench, monkeypatch, on):
    b = bench()
    b.sim.press("CH1", on)

    def start():
        raise tool.Stop("the service did not start")
    monkeypatch.setattr(b, "start", start)
    code, results = run(tool, b, "first_on")
    assert code == 1 and "the service did not start" in json.dumps(results)
    assert ("in the end the person sees CH1 OFF" in bad(results["the_end"])) is on


def test_but_only_looking_asks_for_nothing_then(tool, bench, monkeypatch):
    b = bench()

    def start():
        raise tool.Stop("the service did not start")
    monkeypatch.setattr(b, "start", start)
    code, results = run(tool, b, "look")
    assert code == 1 and "the_end" not in results and "the service did not start" in json.dumps(results)
    assert not b.sim.trace


def test_results_that_cannot_be_saved_are_not_said_to_be(tool, bench, capsys):
    b = bench()
    (b.folder / "results.json").mkdir()
    assert tool.run(b, ["off_first"]) == 1
    said = capsys.readouterr().out
    assert "could not be saved" in said and f"Everything is in {b.folder}" not in said


def test_the_last_look_is_at_each_output(tool, bench):
    """One yes for all of them is too easily said."""
    b = bench()

    def note():
        b.sim.press("CH3", True)
        b.sim.ignore("OUTPut CH3,OFF", 100)
    after_each_step(b, note)
    b.person.says["everything OFF"] = True
    code, results = run(tool, b, "off_first")
    assert code == 1 and bad(results["the_end"]) == ["in the end the person sees CH3 OFF"]


def test_what_is_still_on_then_is_tried_once_more(tool, bench):
    """The cable is out when it ends; the person is asked to help, and plugs it in."""
    b = bench(says={"is CH1 ON": lambda: not b.person.sim.plugged and ctrl_c() or True})
    real = b.person.do

    def do(text, sim=None):
        if b.now["step"] == "the_end" and "cable" in text:
            b.person.sim.plug(True)
        else:
            real(text, sim)
    b.person.do = do
    code, results = run(tool, b, "cable")
    assert code == 1 and b.sim.on_history("CH1") == [True, False, True, False]
    assert results["the_end"]["found"]["off after that"] is True
