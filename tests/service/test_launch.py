"""Starting the service on demand, the dso-service command, and Scope.open routing."""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import time

import pytest

from hantek_dso2000 import Scope
from hantek_dso2000.errors import DsoError, ScopeBusy
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.service import app, launch
from hantek_dso2000.service.endpoint import Endpoint, write_endpoint
from hantek_dso2000.transport import VisaTransport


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
    code = ("from hantek_dso2000 import Scope; s=Scope.open(share=True); "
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
    monkeypatch.setenv("DSO_SERVICE_DIR", str(tmp_path))

    def boom(*a, **k):
        raise DsoError("nope")
    fake = FakeTransport()
    monkeypatch.setattr(launch, "start_service", boom)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="hantek_dso2000"):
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
    from hantek_dso2000.service import server as srv
    from hantek_dso2000.service.client import RemoteTransport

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
    from hantek_dso2000.service.server import ScopeService

    def boom(self):
        raise OSError("port in use")
    monkeypatch.setattr(ScopeService, "start", boom)
    assert app.main(["--fake", "--no-tray"]) == 1
    assert "service failed to start" in (spawn_env / "service.log").read_text(encoding="utf-8")


def test_service_dir_is_absolute_for_relative_env(tmp_path, monkeypatch):
    from hantek_dso2000.service.endpoint import service_dir

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DSO_SERVICE_DIR", "rel-dir")
    d = service_dir()
    assert d.is_absolute() and d == (tmp_path / "rel-dir").resolve()


def test_falls_back_to_direct_when_service_dir_unusable(tmp_path, monkeypatch, caplog):
    def denied(*a, **k):
        raise PermissionError(13, "Access is denied", str(tmp_path / "svc"))
    fake = FakeTransport()
    monkeypatch.setattr(launch, "ensure_service", denied)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="hantek_dso2000"):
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
    """`dso-service --no-tray` in the foreground: Ctrl-C stops it promptly (an untimed wait would not)."""
    import signal
    import threading

    monkeypatch.setenv("DSO_SERVICE_DIR", str(tmp_path))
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
