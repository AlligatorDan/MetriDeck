"""Starting the service on demand, the freescope-service command, and Scope.open routing."""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import time

import pytest

from freescope import Scope
from freescope.errors import DsoError, ScopeBusy
from freescope.fake import FakeTransport
from freescope.instruments.fluke import Fluke123
from freescope.instruments.registry import add_instrument, remove_instrument
from freescope.service import app, launch
from freescope.service.endpoint import Endpoint, write_endpoint
from freescope.transport import VisaTransport

from .conftest import call, raw_client, wait_until


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_stale_endpoint_ignored(spawn_env):
    stale = Endpoint(port=1, token="x", pid=_dead_pid())
    write_endpoint(stale, spawn_env)
    assert launch.find_service() is None
    ep = launch.ensure_service()
    assert ep != stale and ep.port != 1
    assert launch.find_service() == ep


def test_open_starts_service_and_connects(spawn_env):
    s = Scope.open(name="t")
    try:
        assert s.through_service
        assert s.identity.model
    finally:
        s.close()


def test_concurrent_open_starts_one_service(spawn_env):
    code = ("from freescope import Scope; s=Scope.open(share=True); "
            "print(s.transport.status()['clients'] and 'ok')")
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                              env=os.environ.copy()) for _ in range(2)]
    outs = [p.communicate(timeout=14)[0].strip() for p in procs]
    assert outs == ["ok", "ok"]
    log_text = (spawn_env / "service.log").read_text(encoding="utf-8")
    assert log_text.count("service started") == 1
    # only one process holds the lock
    import msvcrt
    with open(spawn_env / "service.lock", "a+b") as f:
        f.seek(0)
        with pytest.raises(OSError):
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)


def test_direct_refused_while_clients_connected(spawn_env):
    s = Scope.open(name="t")
    try:
        with pytest.raises(ScopeBusy) as e:
            Scope.open(direct=True)
        assert str(e.value) == f"scope in use through the service by t (PID {os.getpid()})"
    finally:
        s.close()


def test_falls_back_to_direct_when_service_cannot_start(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path))

    def boom(*a, **k):
        raise DsoError("nope")
    fake = FakeTransport()
    monkeypatch.setattr(launch, "start_service", boom)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="freescope"):
        s = Scope.open()
    assert s.transport is fake and not s.through_service
    assert any("opening USB directly" in r.getMessage() for r in caplog.records)


def test_status_and_stop_commands(spawn_env, capsys):
    assert app.main(["--status"]) == 1
    s = Scope.open(name="t")
    try:
        assert app.main(["--status"]) == 0
        status = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert status["clients"][0]["name"] == "t"
        assert app.main(["--stop"]) == 1
        assert "clients connected: t (PID" in capsys.readouterr().err
    finally:
        s.close()
    deadline = time.monotonic() + 5
    while launch.find_service() is not None and app.main(["--stop"]) != 0:
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert app.main(["--stop", "--force"]) in (0, 1)
    deadline = time.monotonic() + 5
    while launch.find_service() is not None:
        assert time.monotonic() < deadline
        time.sleep(0.1)


def test_stop_force_with_client(spawn_env):
    s = Scope.open(name="t")
    try:
        assert app.main(["--stop", "--force"]) == 0
        deadline = time.monotonic() + 5
        while launch.find_service() is not None:
            assert time.monotonic() < deadline
            time.sleep(0.1)
    finally:
        s.close()


def test_shutdown_reply_arrives_even_if_sending_is_slow(make_service, monkeypatch):
    """The stop must begin only after the ok reply went out (it closes every socket)."""
    from freescope.service import server as srv
    from freescope.service.client import RemoteTransport

    svc, ep = make_service(lambda r, ms: FakeTransport())
    real = srv._Conn.send

    def slow(self, header, payload=b""):
        if header.get("ok") and "client_id" not in header and self.bye:
            time.sleep(0.5)
        real(self, header, payload)
    monkeypatch.setattr(srv._Conn, "send", slow)
    t = RemoteTransport.connect(ep, name="stopper", kind="gui")
    t.shutdown(True)                      # must not raise "lost connection"
    assert svc._stopped.wait(5)


def test_second_instance_waits_for_lock_of_dying_one(spawn_env):
    import msvcrt
    import threading

    lock = open(spawn_env / "service.lock", "a+b")
    lock.seek(0)
    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    result = []
    th = threading.Thread(target=lambda: result.append(app.main(["--fake", "--no-tray", "--idle-minutes", "1"])))
    th.start()
    time.sleep(0.7)
    lock.seek(0)
    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    lock.close()
    deadline = time.monotonic() + 8
    while launch.find_service() is None:
        assert time.monotonic() < deadline, "the waiting instance never took over"
        time.sleep(0.1)
    assert app.main(["--stop", "--force"]) == 0
    th.join(8)
    assert result == [0]


def test_start_failure_is_logged(spawn_env, monkeypatch):
    from freescope.service.server import ScopeService

    def boom(self):
        raise OSError("port in use")
    monkeypatch.setattr(ScopeService, "start", boom)
    assert app.main(["--fake", "--no-tray"]) == 1
    assert "service failed to start" in (spawn_env / "service.log").read_text(encoding="utf-8")


def test_service_dir_is_absolute_for_relative_env(tmp_path, monkeypatch):
    from freescope.service.endpoint import service_dir

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", "rel-dir")
    d = service_dir()
    assert d.is_absolute() and d == (tmp_path / "rel-dir").resolve()


def test_falls_back_to_direct_when_service_dir_unusable(tmp_path, monkeypatch, caplog):
    def denied(*a, **k):
        raise PermissionError(13, "Access is denied", str(tmp_path / "svc"))
    fake = FakeTransport()
    monkeypatch.setattr(launch, "ensure_service", denied)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="freescope"):
        s = Scope.open()
    assert s.transport is fake and not s.through_service
    assert any("scope service unavailable" in r.getMessage() and "opening USB directly" in r.getMessage()
               for r in caplog.records)


def test_open_retries_when_service_stops_before_hello(make_service, monkeypatch):
    """The service idle-stopped between ensure_service and the hello: start/find it again once."""
    fake = FakeTransport()
    dead, dead_ep = make_service(lambda r, ms: fake)
    dead.stop()
    live, live_ep = make_service(lambda r, ms: fake)
    eps = [dead_ep, live_ep]
    calls: list[int] = []

    def ensure(directory=None):
        calls.append(1)
        return eps.pop(0)
    monkeypatch.setattr(launch, "ensure_service", ensure)
    s = Scope.open(name="retry")
    try:
        assert s.through_service and len(calls) == 2
        assert [c["name"] for c in live.status()["clients"]] == ["retry"]
    finally:
        s.close()


def test_headless_service_stops_on_ctrl_c(tmp_path, monkeypatch):
    """`freescope-service --no-tray` in the foreground: Ctrl-C stops it promptly (an untimed wait would not)."""
    import signal
    import threading

    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path))
    fired: list[float] = []
    finished = threading.Event()

    def interrupt():
        deadline = time.monotonic() + 10
        while launch.find_service(tmp_path) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        fired.append(time.monotonic())
        signal.raise_signal(signal.SIGINT)
        if not finished.wait(3):
            app.main(["--stop", "--force"])           # safety net: never leave the main thread stuck

    t = threading.Thread(target=interrupt, daemon=True)
    t.start()
    try:
        assert app.main(["--fake", "--no-tray", "--idle-minutes", "1"]) == 0
        elapsed = time.monotonic() - fired[0]
        assert elapsed < 1.5, f"Ctrl-C took {elapsed:.1f} s"
        assert launch.find_service(tmp_path) is None
    finally:
        finished.set()
        t.join(5)


# ---- instruments --------------------------------------------------------------------------------------

NOTHING = {"ok": True, "added": [], "removed": [], "replaced": []}


def _reload(ep) -> dict:
    s = raw_client(ep, name="reload", share=True, protocol=2)
    try:
        return call(s, {"op": "reload_instruments"})[0]
    finally:
        call(s, {"op": "bye"})
        s.close()


def _meters(ep) -> dict:
    status = launch.fetch_status(ep, protocol=2)
    return {ident: entry.get("port") for ident, entry in status["instruments"].items()}


def test_fake_service_serves_exactly_hantek_and_fluke123(spawn_env, monkeypatch):
    registry = spawn_env / "instruments.json"
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(registry))
    add_instrument("fluke123", "COM250", id="bench")
    add_instrument("fluke123", "COM251")                       # the id the simulated meter has, elsewhere
    ep = launch.ensure_service()
    expected = {"hantek": None, "fluke123": "FAKE"}
    assert _meters(ep) == expected and list(_meters(ep)) == ["hantek", "fluke123"]
    meter = Fluke123.connect("fluke123", share=True, name="t")
    try:
        assert meter.identity.startswith("FLUKE 123") and meter.status().on     # the simulated meter answers
        add_instrument("fluke123", "COM252", id="third")
        remove_instrument("fluke123")
        assert _reload(ep) == NOTHING
        assert _meters(ep) == expected
        assert launch.fetch_status(ep, protocol=2)["instruments"]["fluke123"]["retiring"] is False
        assert meter.status().on
    finally:
        meter.close()


def test_status_command_prints_every_instrument(spawn_env, capsys):
    launch.ensure_service()
    assert app.main(["--status"]) == 0
    status = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert status["protocol"] == 2 and list(status["instruments"]) == ["hantek", "fluke123"]
    assert {"usb", "resource", "holder", "waiting", "clients"} <= set(status)


def test_real_service_takes_its_instruments_from_the_registry(tmp_path, monkeypatch):
    """Without --fake. No port is opened and no USB: nothing uses an instrument here."""
    import threading

    def no_usb(*a, **k):
        raise AssertionError("this test must not open USB")

    monkeypatch.setattr(VisaTransport, "open", no_usb)
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(tmp_path / "instruments.json"))
    add_instrument("fluke123", "COM250", id="bench")
    result = []
    thread = threading.Thread(
        target=lambda: result.append(app.main(["--no-tray", "--idle-minutes", "1"])), daemon=True)
    thread.start()
    try:
        wait_until(lambda: launch.find_service(tmp_path) is not None, timeout=10)
        ep = launch.find_service(tmp_path)
        assert _meters(ep) == {"hantek": None, "bench": "COM250"}
        add_instrument("fluke123", "COM251")
        remove_instrument("bench")
        assert _reload(ep) == {**NOTHING, "added": ["fluke123"], "removed": ["bench"]}
        assert _meters(ep) == {"hantek": None, "fluke123": "COM251"}    # never opened: done by the reply
    finally:
        if launch.find_service(tmp_path) is not None:
            app.main(["--stop", "--force"])
        thread.join(10)
    assert result == [0]
