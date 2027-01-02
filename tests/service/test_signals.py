"""SIGTERM and SIGHUP stop the service in order, as Ctrl+C does (#92). Each service runs in a process of its own: without
a handler the signal ends that."""
import os
import signal
import subprocess
import sys

import pytest

SIGNALS = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]

# `metrideck service --fake`, with a program that has switched the generator on. Then `{then}` happens, on another thread.
SERVICE = """
import os, signal, sys, threading, time
from metrideck import fake
from metrideck.scope import Scope
from metrideck.service import app, launch, server
from metrideck.service.client import RemoteTransport

scopes, real, real_stop = [], fake.FakeTransport, server.ScopeService.stop
fake.FakeTransport = lambda: scopes.append(real()) or scopes[-1]

def program():
    while (ep := launch.find_service()) is None:
        time.sleep(0.05)
    global client
    client = RemoteTransport.connect(ep, name="script")
    Scope(client).gen.enabled = True
    print("generator on:", scopes[0].state["DDS:SWIT"], flush=True)
    {then}

{first}
threading.Thread(target=program, daemon=True).start()
code = app.main(["--fake", "--idle-minutes", "1", *sys.argv[1:]])
print("generator on:", scopes[0].state["DDS:SWIT"], "endpoint:", launch.find_service(), "code:", code)
"""


def run(tmp_path, *args, then="", first=""):
    return subprocess.run([sys.executable, "-c", SERVICE.format(then=then, first=first), *args], text=True, timeout=60,
                          capture_output=True, env={**os.environ, "METRIDECK_SERVICE_DIR": str(tmp_path),
                                                    "QT_QPA_PLATFORM": "offscreen"})


@pytest.mark.parametrize("args", [["--no-tray"], []], ids=["headless", "tray"])
@pytest.mark.parametrize("name", SIGNALS)
def test_a_signal_stops_the_service_in_order(tmp_path, name, args):
    if not args:
        pytest.importorskip("PySide6")
    done = run(tmp_path, *args, then=f"signal.raise_signal(signal.{name})")
    assert done.stdout.splitlines() == ["generator on: True", "generator on: False endpoint: None code: 0"], done
    log = (tmp_path / "service.log").read_text(encoding="utf-8")
    assert f"{name}: stopping" in log and "scope service stopped" in log


def test_the_log_names_the_signal_however_late_its_thread_gets_to_it(tmp_path):
    first = """
import logging
info = logging.Logger.info
def late(self, msg, *args, **kw):
    if msg == "%s: stopping":
        time.sleep(0.5)
    info(self, msg, *args, **kw)
logging.Logger.info = late"""
    done = run(tmp_path, "--no-tray", first=first, then="signal.raise_signal(signal.SIGTERM)")
    assert done.stdout.splitlines()[-1] == "generator on: False endpoint: None code: 0", done
    assert "SIGTERM: stopping" in (tmp_path / "service.log").read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no signals from one process to another")
@pytest.mark.parametrize("name", SIGNALS)
def test_a_signal_from_another_process(tmp_path, name):
    done = run(tmp_path, "--no-tray", then=f"import subprocess; subprocess.run(['kill', '-{name[3:]}', str(os.getpid())])")
    assert done.stdout.splitlines() == ["generator on: True", "generator on: False endpoint: None code: 0"], done


def test_further_signals_do_not_interrupt_the_clean_up(tmp_path):
    first = """
def stop(self, **kw):
    for _ in range(3):
        signal.raise_signal(signal.SIGTERM)
        time.sleep(0.1)
    real_stop(self, **kw)
server.ScopeService.stop = stop"""
    done = run(tmp_path, "--no-tray", first=first, then="signal.raise_signal(signal.SIGTERM)")
    assert done.stdout.splitlines()[-1] == "generator on: False endpoint: None code: 0", done


def test_a_signal_while_the_service_starts_counts_once_it_has_started(tmp_path):
    first = """
real_start = server.ScopeService.start
def start(self):
    signal.raise_signal(signal.SIGTERM)
    time.sleep(0.3)
    print("starts:", not self._stopping, flush=True)
    return real_start(self)
server.ScopeService.start = start
program = lambda: None"""
    done = run(tmp_path, "--no-tray", first=first)
    assert done.stdout.splitlines() == ["starts: True", "generator on: False endpoint: None code: 0"], done


def test_a_clean_up_that_never_ends_does_not_keep_the_process(tmp_path):
    done = run(tmp_path, "--no-tray", then="signal.raise_signal(signal.SIGTERM)",
               first="app._SIGNAL_STOP_LIMIT_S = 0.5\nserver.ScopeService.stop = lambda self, **kw: time.sleep(600)")
    assert done.returncode == 128 + signal.SIGTERM, done
    assert "may still be on" in (tmp_path / "service.log").read_text(encoding="utf-8")


def test_an_ignored_signal_stays_ignored(tmp_path):
    """`nohup metrideck service` goes on when its terminal is closed."""
    done = run(tmp_path, "--no-tray", first="signal.signal(signal.SIGTERM, signal.SIG_IGN)",
               then="signal.raise_signal(signal.SIGTERM); time.sleep(1); print('goes on', flush=True); "
                    "signal.raise_signal(signal.SIGINT)")
    assert done.stdout.splitlines() == ["generator on: True", "goes on", "generator on: False endpoint: None code: 0"], done


def test_afterwards_the_signals_mean_what_they_did_before(tmp_path):
    done = run(tmp_path, "--no-tray", then="app.main(['--stop', '--force']); signal.raise_signal(signal.SIGINT)",
               first="import atexit\natexit.register(lambda: print(signal.getsignal(signal.SIGTERM) == signal.SIG_DFL))")
    assert done.stdout.splitlines()[-1] == "True", done
