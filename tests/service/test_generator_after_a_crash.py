"""The generator when a program is interrupted or dies, and while its settings are put back (K11, K12, K13)."""
import contextlib
import os
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.scope import Scope
from metrideck.service.client import RemoteTransport
from metrideck.service.server import ScopeService


@pytest.fixture
def served():
    fake = FakeTransport()
    svc = ScopeService(lambda _sn, _t: fake, idle_s=60.0)
    ep = svc.start()
    opened = []

    def connect(**kw):
        opened.append(RemoteTransport.connect(ep, name="test", pid=1234, **kw))
        return opened[-1]

    yield fake, connect
    for t in opened:
        t.close()
    svc.stop()


def on(fake) -> bool:
    return fake.state["DDS:SWIT"]


def wait_until(what, timeout=5.0):
    end = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_ctrl_c_with_an_answer_that_never_comes_in_time_switches_the_generator_off(served, monkeypatch):
    monkeypatch.setattr("metrideck.service.client._MIN_SOCKET_TIMEOUT_S", 0.15)
    fake, connect = served
    transport = connect(timeout_ms=50)
    write, armed, interrupts, real_select = fake.write, [], [], select.select

    def slow_write(cmd):
        if armed and cmd.strip().upper() == ":CHAN1:SCAL?":
            time.sleep(0.5)
        return write(cmd)

    def interrupted(*args):
        if armed and not interrupts and transport._in_flight:
            interrupts.append(1)
            raise KeyboardInterrupt
        return real_select(*args)

    fake.write = slow_write
    monkeypatch.setattr("metrideck.service.client.select.select", interrupted)
    scope = Scope(transport)
    with pytest.raises(KeyboardInterrupt), scope.preserved():
        scope.gen.enabled = True
        assert on(fake)
        armed.append(1)
        transport.query(":CHAN1:SCAL?")
    assert interrupts and transport.lost is not None
    wait_until(lambda: not on(fake))


@pytest.mark.parametrize("use", [lambda s: setattr(s.gen, "enabled", True),
                                 lambda s: s.gen.set("sine", 2000.0, 5.0)])
def test_a_program_that_dies_with_the_generator_in_use_leaves_it_off(served, use):
    fake, connect = served
    fake.write(":DDS:SWITch ON")
    t = connect()
    with pytest.raises(DsoError), t.hold():
        use(Scope(t))
        t.abort()
        t.query("*IDN?")
    wait_until(lambda: not on(fake))


def test_a_program_that_dies_without_touching_the_generator_leaves_it_on(served):
    fake, connect = served
    fake.write(":DDS:SWITch ON")
    t = connect()
    with pytest.raises(DsoError), t.hold():
        Scope(t).timebase.scale = 1e-3
        t.abort()
        t.query("*IDN?")
    connect().query("*IDN?")                            # served once the dead one is cleaned up
    assert on(fake)


def test_a_program_that_ends_normally_can_leave_the_generator_on(served):
    fake, connect = served
    t = connect()
    with t.hold():
        Scope(t).gen.enabled = True
    t.close()
    connect().query("*IDN?")
    assert on(fake)


@pytest.mark.parametrize("end, left_on", [("", True), ("raise ValueError", True), ("import os; os._exit(1)", False)])
def test_a_script_that_never_closes_the_scope(tmp_path, end, left_on):
    """Its generator stays on if the script comes to its end, and goes off if it is killed."""
    fake = FakeTransport()
    svc = ScopeService(lambda _sn, _t: fake, idle_s=60.0, endpoint_dir=tmp_path)
    ep = svc.start()
    try:
        subprocess.run([sys.executable, "-c", "from metrideck import Scope\nscope = Scope.open()\n"
                                              f"scope.gen.enabled = True\n{end}"],
                       env={**os.environ, "METRIDECK_SERVICE_DIR": str(tmp_path)}, timeout=60, capture_output=True)
        after = RemoteTransport.connect(ep, name="next")
        after.query("*IDN?")
        assert on(fake) is left_on
        after.close()
    finally:
        svc.stop()


# ---- putting settings back while the generator is on

def spied(fake) -> list:
    """The generator settings that are written while it is on."""
    live, write = [], fake.write

    def spy(cmd):
        if on(fake) and cmd.strip().upper().startswith(":DDS") and "SWIT" not in cmd.upper() and "?" not in cmd:
            live.append(cmd)
        write(cmd)

    fake.write = spy
    return live


def test_the_generator_is_off_while_its_settings_are_put_back():
    fake = FakeTransport()
    scope = Scope(fake)
    scope.gen.set("sine", 1000.0, 1.0, offset=0.0)
    scope.gen.enabled = True
    live = spied(fake)
    with scope.preserved():
        scope.gen.set("sine", 1e6, 5.0, offset=0.5)
        live.clear()
    assert live == [] and on(fake)
    assert (fake.state["DDS:FREQ"], fake.state["DDS:AMP"]) == (1000.0, 1.0)


def test_a_generator_whose_settings_are_right_already_is_not_interrupted():
    fake = FakeTransport()
    scope = Scope(fake)
    scope.gen.enabled = True
    snap, sent, write = scope.settings(), [], fake.write
    fake.write = lambda cmd: (sent.append(cmd), write(cmd))
    scope.apply_settings(snap)
    assert not [c for c in sent if "SWIT" in c.upper() and "?" not in c]


def test_a_generator_with_a_setting_that_could_not_be_put_back_stays_off(caplog):
    fake = FakeTransport()
    scope = Scope(fake)
    scope.gen.set("sine", 1000.0, 1.0)
    scope.gen.enabled = True
    write = fake.write
    with scope.preserved():
        scope.gen.set("sine", 1000.0, 5.0)
        fake.write = lambda cmd: None if cmd.strip().upper().startswith(":DDS:AMP ") else write(cmd)
    assert not on(fake) and "not switched on again" in caplog.text


# ---- a signal handler with the same connection

@contextlib.contextmanager
def signal_while_it_is_asked(fake, question: str, handler):
    """Ctrl+C comes once the scope has been asked `question`, which it answers after `handler` has run."""
    asked, handled, write = threading.Event(), threading.Event(), fake.write

    def slow(cmd):
        if cmd.strip().upper() == question:
            asked.set()
            handled.wait(10)
        return write(cmd)

    def handle(*_a):
        try:
            handler()
        finally:
            handled.set()

    def press():
        if asked.wait(10):
            signal.raise_signal(signal.SIGINT)
    fake.write, before = slow, signal.signal(signal.SIGINT, handle)
    presses = threading.Thread(target=press, daemon=True)
    presses.start()
    try:
        yield
    finally:
        presses.join()
        signal.signal(signal.SIGINT, before)
        fake.write = write


def test_a_signal_handler_does_not_get_the_answer_to_another_question(served):
    fake, connect = served
    transport, said = connect(), []

    def handler():
        with pytest.raises(DsoError, match="in the middle of another request"):
            transport.query(":CHAN1:SCAL?")
        said.append("refused")

    with signal_while_it_is_asked(fake, ":TIM:SCAL?", handler):
        assert float(transport.query(":TIM:SCAL?")) == fake.state["TIM:SCAL"]
    assert said == ["refused"]
    assert float(transport.query(":CHAN1:SCAL?")) == fake.state["CHAN1:SCAL"]


def test_an_error_of_a_signal_handler_does_not_cost_the_connection(served):
    fake, connect = served
    transport = connect()
    with signal_while_it_is_asked(fake, ":TIM:SCAL?", lambda: transport.query(":CHAN1:SCAL?")):
        with pytest.raises(DsoError, match="in the middle of another request"):
            transport.query(":TIM:SCAL?")
    assert float(transport.query(":CHAN1:SCAL?")) == fake.state["CHAN1:SCAL"]
