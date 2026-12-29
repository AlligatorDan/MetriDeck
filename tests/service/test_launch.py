"""Starting the service on demand, the metrideck service command, and Scope.open routing."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time

import pytest

from metrideck import Scope
from metrideck.errors import DsoError, ScopeBusy, ServiceGone
from metrideck.fake import FakeTransport
from metrideck.instruments.fluke import Fluke123
from metrideck.instruments.registry import add_instrument, remove_instrument
from metrideck.service import app, launch
from metrideck.service.endpoint import Endpoint, process_alive, try_lock_file, unlock_file, write_endpoint
from metrideck.transport import VisaTransport

from auxio.rig import TEXT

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


def test_as_a_person_has_it_with_its_tray_icon_and_one_of_everything(spawn_env, monkeypatch):
    """The real command line, no simulation: until somebody asks for an instrument, the service opens none. (Those that have
    a description file once ended it as soon as it had begun, and only the tray icon knew why.)"""
    pytest.importorskip("PySide6")
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--idle-minutes 1")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(spawn_env / "profiles"))
    (spawn_env / "profiles").mkdir()
    (spawn_env / "profiles" / "board.yaml").write_text(TEXT, "utf-8")
    listed = {"fluke123": ("fluke123", None, "COM98"), "openlcr": ("openlcr", None, "COM99"),
              "psu": ("siglent-spd3303x", "tcp://192.0.2.10:5025", None), "load": ("siglent-sdl1020x", "tcp://192.0.2.11:5025", None),
              "board": ("bench-fixture", None, "COM97"), "gone": ("nobody-knows-it", None, "COM96")}
    (spawn_env / "instruments.json").write_text(json.dumps({"format": 1, "instruments": [
        {"id": ident, "model": model, **({"address": address} if address else {"port": port})}
        for ident, (model, address, port) in listed.items()]}), "utf-8")
    ep = launch.start_service()
    log = spawn_env / "service.log"
    for _ in range(10):                                     # (its icon is there one second after it has begun)
        time.sleep(0.2)
        status = launch.fetch_status(ep, 5.0, protocol=2)
        assert status is not None and process_alive(ep.pid), log.read_text("utf-8")
    assert set(listed) - {"gone"} <= set(status["instruments"]) and status["usb"] != "open"
    assert {entry.get("state") for entry in status["instruments"].values()} <= {None, "closed"}
    assert "ERROR" not in log.read_text("utf-8")


def test_open_starts_service_and_connects(spawn_env):
    s = Scope.open(name="t")
    try:
        assert s.through_service
        assert s.identity.model
    finally:
        s.close()


def test_concurrent_open_starts_one_service(spawn_env):
    code = ("from metrideck import Scope; s=Scope.open(share=True); "
            "print(s.transport.status()['clients'] and 'ok')")
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                              env=os.environ.copy()) for _ in range(2)]
    outs = [p.communicate(timeout=14)[0].strip() for p in procs]
    assert outs == ["ok", "ok"]
    log_text = (spawn_env / "service.log").read_text(encoding="utf-8")
    assert log_text.count("service started") == 1
    # only one process holds the lock
    with open(spawn_env / "service.lock", "a+b") as f:
        assert not try_lock_file(f)


def test_direct_refused_while_clients_connected(spawn_env):
    s = Scope.open(name="t")
    try:
        with pytest.raises(ScopeBusy) as e:
            Scope.open(direct=True)
        assert str(e.value) == f"scope in use through the service by t (PID {os.getpid()})"
    finally:
        s.close()


def test_falls_back_to_direct_when_service_cannot_start(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))

    def boom(*a, **k):
        raise DsoError("nope")
    fake = FakeTransport()
    monkeypatch.setattr(launch, "start_service", boom)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="metrideck"):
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


@pytest.mark.parametrize("at", ["connect", "shutdown"])
def test_somebody_else_has_just_stopped_it(make_service, monkeypatch, capsys, at):
    """What was wanted is so."""
    svc, _ep = make_service(lambda r, ms: FakeTransport())
    real = getattr(app.RemoteTransport, at)

    def too_late(*args, **kw):
        svc.stop()
        return real(*args, **kw)
    monkeypatch.setattr(app.RemoteTransport, at, too_late)
    assert app.main(["--stop"]) == 0
    assert "the service was already being stopped" in capsys.readouterr().err


def test_the_connection_breaks_and_it_still_runs(make_service, monkeypatch, capsys):
    svc, _ep = make_service(lambda r, ms: FakeTransport())

    def breaks(self, _force):
        raise ServiceGone("lost connection to the scope service")
    monkeypatch.setattr(app.RemoteTransport, "shutdown", breaks)
    assert app.main(["--stop"]) == 1 and not svc.is_stopped()
    assert "lost connection" in capsys.readouterr().err


def test_shutdown_reply_arrives_even_if_sending_is_slow(make_service, monkeypatch):
    """The stop must begin only after the ok reply went out (it closes every socket)."""
    from metrideck.service import server as srv
    from metrideck.service.client import RemoteTransport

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
    import threading

    lock = open(spawn_env / "service.lock", "a+b")
    assert try_lock_file(lock)
    result = []
    th = threading.Thread(target=lambda: result.append(app.main(["--fake", "--no-tray", "--idle-minutes", "1"])))
    th.start()
    time.sleep(0.7)
    unlock_file(lock)
    lock.close()
    deadline = time.monotonic() + 8
    while launch.find_service() is None:
        assert time.monotonic() < deadline, "the waiting instance never took over"
        time.sleep(0.1)
    assert app.main(["--stop", "--force"]) == 0
    th.join(8)
    assert result == [0]


def test_start_failure_is_logged(spawn_env, monkeypatch):
    from metrideck.service.server import ScopeService

    def boom(self):
        raise OSError("port in use")
    monkeypatch.setattr(ScopeService, "start", boom)
    assert app.main(["--fake", "--no-tray"]) == 1
    assert "service failed to start" in (spawn_env / "service.log").read_text(encoding="utf-8")


def test_service_dir_is_absolute_for_relative_env(tmp_path, monkeypatch):
    from metrideck.service.endpoint import service_dir

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", "rel-dir")
    d = service_dir()
    assert d.is_absolute() and d == (tmp_path / "rel-dir").resolve()


def test_falls_back_to_direct_when_service_dir_unusable(tmp_path, monkeypatch, caplog):
    def denied(*a, **k):
        raise PermissionError(13, "Access is denied", str(tmp_path / "svc"))
    fake = FakeTransport()
    monkeypatch.setattr(launch, "ensure_service", denied)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, r=None, t=3000: fake))
    with caplog.at_level(logging.WARNING, logger="metrideck"):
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
    """`metrideck service --no-tray` in the foreground: Ctrl-C stops it promptly (an untimed wait would not)."""
    import signal
    import threading

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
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
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(registry))
    add_instrument("fluke123", "COM250", id="bench")
    add_instrument("fluke123", "COM251")                       # the id the simulated meter has, elsewhere
    ep = launch.ensure_service()
    expected = {"hantek": None, "fluke123": "FAKE", "openlcr": "FAKELCR"}
    assert _meters(ep) == expected and list(_meters(ep)) == ["hantek", "fluke123", "openlcr"]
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
    assert status["protocol"] == 2 and list(status["instruments"]) == ["hantek", "fluke123", "openlcr"]
    assert {"usb", "resource", "holder", "waiting", "clients"} <= set(status)


# ---- cancelling an open (the Log tab's Stop during startup) -------------------------------------------


@pytest.fixture
def no_service_and_no_usb(tmp_path, monkeypatch):
    """Neither of the two things a failing `Scope.open` might fall back to: starting a service, or
    opening USB itself. Both are recorded, so a test can see which one it did."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    started: list = []
    opened: list = []
    monkeypatch.setattr(launch, "start_service", lambda *a, **k: started.append(k))
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, *a, **k: opened.append(a)))
    return type("Refused", (), {"started": started, "opened": opened})


def test_open_passes_cancel_and_sockets_to_the_service(tmp_path, monkeypatch, no_service_and_no_usb):
    """`cancel` and `on_socket` travel to `ensure_service` and to the `hello`, so another thread can end
    a connect that is blocked - the discovery read or a `hello` queued for the scope."""
    import threading

    from metrideck.service.client import RemoteTransport

    cancel, seen_sockets = threading.Event(), []
    on_socket = seen_sockets.append
    seen: list[dict] = []
    ep = Endpoint(port=1, token="x", pid=os.getpid())

    def ensure(*a, **k):
        seen.append(k)
        return ep

    def connect(endpoint, **k):
        seen.append(k)
        raise DsoError("nope")                        # nothing to connect to: the open ends here

    monkeypatch.setattr(launch, "ensure_service", ensure)
    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError):
        Scope.open(cancel=cancel, on_socket=on_socket)
    assert all(k.get("cancel") is cancel and k.get("on_socket") is on_socket for k in seen)
    assert no_service_and_no_usb.opened == []


def test_open_cancelled_is_cancelled_and_never_a_direct_open(tmp_path, monkeypatch, no_service_and_no_usb):
    """Cancelled while looking for the service: the answer is `cancelled`, not "no service", so no service
    is started and USB is never opened directly on cancellation's account."""
    import threading

    cancel = threading.Event()

    def find(*a, **k):
        assert k["cancel"] is cancel, "the discovery read is not cancellable"
        cancel.set()                                   # cancelled while it was looking
        raise DsoError("cancelled")                    # what `check_cancel` raises

    monkeypatch.setattr(launch, "find_service", find)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=cancel, on_socket=lambda s: None)
    assert str(e.value) == "cancelled"
    assert no_service_and_no_usb.started == [] and no_service_and_no_usb.opened == []


def test_open_cancelled_during_hello_never_opens_usb(tmp_path, monkeypatch, no_service_and_no_usb):
    """Cancelled while the `hello` was queued for the scope: no retry, and no falling back to USB."""
    import threading

    from metrideck.service.client import RemoteTransport

    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(launch, "ensure_service", lambda *a, **k: Endpoint(port=1, token="x",
                                                                          pid=os.getpid()))
    tries: list[int] = []

    def connect(endpoint, **k):
        tries.append(1)
        launch.check_cancel(k["cancel"])               # as a cancelled `hello` does
        raise AssertionError("unreachable")

    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=cancel, on_socket=lambda s: None)
    assert str(e.value) == "cancelled"
    assert len(tries) == 1 and no_service_and_no_usb.opened == []


def test_open_cancelled_during_a_lost_connection_never_retries(tmp_path, monkeypatch,
                                                               no_service_and_no_usb):
    """The lost-connection retry is not taken once the caller has cancelled, and never ends at USB."""
    import threading

    from metrideck.service.client import RemoteTransport

    cancel = threading.Event()
    monkeypatch.setattr(launch, "ensure_service", lambda *a, **k: Endpoint(port=1, token="x",
                                                                          pid=os.getpid()))
    tries: list[int] = []

    def connect(endpoint, **k):
        tries.append(1)
        cancel.set()                                   # cancelled during this hello
        raise DsoError("lost connection to the scope service")

    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=cancel, on_socket=lambda s: None)
    assert str(e.value) == "cancelled", "a cancelled open says what it is, not what it lost"
    assert len(tries) == 1, "a cancelled open retried, and then fell through to USB"
    assert no_service_and_no_usb.opened == []


def test_open_cancelled_without_the_token_never_opens_usb(tmp_path, monkeypatch, no_service_and_no_usb):
    """An explicit `cancelled` out of the discovery read ends the open on its own words. The caller's token
    was never set on this thread, and a cancelled connect is never a reason to take USB for itself."""
    import threading

    def find(*a, **k):
        raise DsoError("cancelled")                                # what `check_cancel` raises

    monkeypatch.setattr(launch, "find_service", find)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=threading.Event(), on_socket=lambda s: None)   # the token itself stays unset
    assert str(e.value) == "cancelled"
    assert no_service_and_no_usb.opened == [] and no_service_and_no_usb.started == []


def test_open_a_cancelled_hello_never_opens_usb_without_the_token(tmp_path, monkeypatch,
                                                                  no_service_and_no_usb):
    """The same at the `hello`: the words say the connect was ended on purpose, so there is no retry and no
    falling back to USB, whatever the caller's token says."""
    import threading

    from metrideck.service.client import RemoteTransport

    monkeypatch.setattr(launch, "ensure_service",
                        lambda *a, **k: Endpoint(port=1, token="x", pid=os.getpid()))

    def connect(endpoint, **k):
        raise DsoError("cancelled")

    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=threading.Event(), on_socket=lambda s: None)
    assert str(e.value) == "cancelled"
    assert no_service_and_no_usb.opened == []


def test_a_service_only_open_refuses_rather_than_opening_usb(tmp_path, monkeypatch, no_service_and_no_usb):
    """A log has no business holding the scope itself: `service_only=True` is for it, and a service it
    cannot reach is the open's ending, in words, with USB never opened. A plain open keeps its fallback."""

    def ensure(*a, **k):
        raise DsoError("the scope service would not start")

    monkeypatch.setattr(launch, "ensure_service", ensure)
    with pytest.raises(DsoError) as e:
        Scope.open(service_only=True)
    assert "would not start" in str(e.value)
    assert no_service_and_no_usb.opened == []
    Scope.open()                                                   # the legacy caller: the fallback stays
    assert len(no_service_and_no_usb.opened) == 1


def test_service_only_and_direct_are_opposite_ways_to_open():
    """Asking to be opened without the service and only through it at once is a bug in the caller."""
    with pytest.raises(ValueError):
        Scope.open(service_only=True, direct=True)


def test_a_stop_after_a_lost_hello_ends_the_open_before_the_retry_looks_again(tmp_path, monkeypatch,
                                                                            no_service_and_no_usb):
    """The token is looked at at the top of the retry, before the service is looked for again.

    A lost `hello` is weighed up, and the retry's own look at the token is the last moment before the open
    asks the service where it went. A Stop that lands there ends the open on the spot: the retry's discovery
    - and the `hello` that would follow it - are never started behind a Stop."""
    import threading

    from metrideck.service.client import RemoteTransport

    class WatchedToken(threading.Event):
        """The Stop token with its asks counted. The test presses Stop at the second ask, which is the
        retry's own look at the token; where the open looks for the service is what that tells us."""

        def __init__(self) -> None:
            super().__init__()
            self.asks = 0

        def is_set(self):
            self.asks += 1
            if self.asks == 2:                    # the retry is about to look for the service again
                super().set()                     # ... and that is when the Stop arrives
            return super().is_set()

    cancel = WatchedToken()
    ensures: list[int] = []
    tries: list[int] = []

    def ensure(*a, **k):
        ensures.append(len(ensures) + 1)
        return Endpoint(port=1, token="x", pid=os.getpid())

    def connect(endpoint, **k):
        tries.append(len(tries) + 1)
        if len(tries) == 1:
            raise DsoError("lost connection to the scope service")     # as when the service idle-stops
        raise AssertionError("a `hello` was queued after the Stop")

    monkeypatch.setattr(launch, "ensure_service", ensure)
    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError) as e:
        Scope.open(cancel=cancel, on_socket=lambda s: None)
    assert str(e.value) == "cancelled"
    assert cancel.asks == 2, f"the token was asked {cancel.asks} times: the test's moment never came"
    assert len(ensures) == 1, "the retry looked for the service again after the Stop"
    assert len(tries) == 1, "a second `hello` was queued after the Stop"
    assert no_service_and_no_usb.opened == []


def test_a_stop_during_the_fallback_warning_never_opens_usb(tmp_path, monkeypatch, no_service_and_no_usb):
    """The last look at the token is the one that matters here. A caller that keeps the legacy fallback
    says in the log what it is about to do, and the Stop can land in that gap between saying it and doing
    it: the open ends on the Stop, with the scope never taken off the service's hands."""
    import logging
    import threading

    cancel = threading.Event()

    def ensure(*a, **k):
        raise DsoError("the scope service would not start")

    class StopsTheWarning(logging.Handler):
        """The Stop arrives at the very moment the open is explaining the fallback."""

        def emit(self, record):
            cancel.set()

    monkeypatch.setattr(launch, "ensure_service", ensure)
    handler = StopsTheWarning()
    logging.getLogger("metrideck").addHandler(handler)
    try:
        with pytest.raises(DsoError) as e:
            Scope.open(cancel=cancel)
    finally:
        logging.getLogger("metrideck").removeHandler(handler)
    assert str(e.value) == "cancelled"
    assert no_service_and_no_usb.opened == [], "USB was opened after the Stop arrived"


def test_direct_open_ignores_cancel(tmp_path, monkeypatch, no_service_and_no_usb):
    """A direct open is one that never asks the service, so it has nothing to cancel: `cancel` and
    `on_socket` are simply ignored."""
    import threading

    transport = FakeTransport()
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, *a, **k: transport))
    s = Scope.open(direct=True, cancel=cancel, on_socket=lambda sock: None)
    try:
        assert s.transport is transport and not s.through_service
    finally:
        s.close()


def test_open_without_cancel_is_unchanged(tmp_path, monkeypatch, no_service_and_no_usb):
    """An open that was not given a cancel token asks for no extra arguments: the service call is exactly
    what it was before a Log tab could stop it."""
    from metrideck.service.client import RemoteTransport

    seen: list[dict] = []
    monkeypatch.setattr(launch, "ensure_service", lambda *a, **k: Endpoint(port=1, token="x",
                                                                          pid=os.getpid()))

    def connect(endpoint, **k):
        seen.append(k)
        raise DsoError("nope")

    monkeypatch.setattr(RemoteTransport, "connect", connect)
    with pytest.raises(DsoError):
        Scope.open()
    assert "cancel" not in seen[0] and "on_socket" not in seen[0]


def test_real_service_takes_its_instruments_from_the_registry(tmp_path, monkeypatch):
    """Without --fake. No port is opened and no USB: nothing uses an instrument here."""
    import threading

    def no_usb(*a, **k):
        raise AssertionError("this test must not open USB")

    monkeypatch.setattr(VisaTransport, "open", no_usb)
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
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


def test_service_and_tray_commands_support_frozen_bundle(tmp_path, monkeypatch):
    from metrideck.service import tray

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "alone" / "MetriDeck.exe"))   # (a venv has a metrideck.exe beside it)
    assert launch._service_command(["--no-tray"], ["--fake"]) == [sys.executable, "service", "--no-tray", "--fake"]
    assert tray.ServiceTray._desk_command() == [sys.executable]

    cli_exe = tmp_path / "metrideck-cli.exe"
    gui_exe = tmp_path / "MetriDeck.exe"
    cli_exe.write_bytes(b"")
    gui_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(cli_exe))
    monkeypatch.setattr(tray.os, "name", "nt")
    assert tray.ServiceTray._desk_command() == [str(gui_exe)]


def test_posix_process_alive_reaps_exited_child(monkeypatch):
    from metrideck.service import endpoint

    reaped: list[tuple[int, int]] = []

    def fake_waitpid(pid, options):
        reaped.append((pid, options))
        return (pid, 0)

    monkeypatch.setattr(endpoint.os, "name", "posix")
    monkeypatch.setattr(endpoint.os, "WNOHANG", 1, raising=False)
    monkeypatch.setattr(endpoint.os, "waitpid", fake_waitpid, raising=False)

    assert endpoint.process_alive(43210) is False
    assert reaped == [(43210, 1)]


def test_posix_file_locking_branch(tmp_path, monkeypatch):
    import errno
    import types

    from metrideck.service import endpoint

    calls: list[tuple[int, int]] = []
    held = False

    def fake_flock(fd, op):
        nonlocal held
        calls.append((fd, op))
        if op == (2 | 4):
            if held:
                raise OSError(errno.EAGAIN, "busy")
            held = True
        elif op == 8:
            held = False

    fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=fake_flock)
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(endpoint.os, "name", "posix")

    lock_path = tmp_path / "posix.lock"
    with open(lock_path, "a+b") as first, open(lock_path, "a+b") as second:
        assert endpoint.try_lock_file(first) is True
        assert endpoint.try_lock_file(second) is False
        endpoint.unlock_file(first)
        assert endpoint.try_lock_file(second) is True
        endpoint.unlock_file(second)
    assert len(calls) == 5


def test_posix_process_waiter_polls_until_exit(monkeypatch):
    states = iter([True, True, False])
    monkeypatch.setattr(app.os, "name", "posix")
    monkeypatch.setattr(app, "process_alive", lambda pid: next(states, False))

    exited = app._process_waiter(os.getpid() + 12345)
    assert exited is not None
    assert exited(1.0) is True
    assert app._process_waiter(os.getpid()) is None


def test_stopping_a_service_that_does_not_answer_says_so(tmp_path, monkeypatch, capsys):
    """Not "is not running", which would send the person away while it still has the instruments."""
    import socket

    from metrideck.service import app
    from metrideck.service.endpoint import Endpoint, write_endpoint

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        write_endpoint(Endpoint(listener.getsockname()[1], "t", os.getpid()))
        assert app.main(["--stop"]) == 1
    said = capsys.readouterr().err
    assert "does not answer" in said and str(os.getpid()) in said


@pytest.mark.parametrize("answers", [0, 1], ids=["whether one runs", "what it has"])
def test_the_question_for_an_instrument_can_be_given_up(tmp_path, monkeypatch, answers):
    """While the service does not answer. The desktop's Stop closes the socket that is waited for."""
    import socket
    import threading

    from metrideck.service.protocol import recv_msg, send_msg

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    cancel, socks, said = threading.Event(), [], []

    def ask() -> None:
        try:
            said.append(launch.service_entry("fixture", cancel=cancel, on_socket=socks.append))
        except DsoError as exc:
            said.append(str(exc))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        write_endpoint(Endpoint(listener.getsockname()[1], "t", os.getpid()))
        thread = threading.Thread(target=ask, daemon=True)
        thread.start()
        for _ in range(answers):
            conn, _addr = listener.accept()
            with conn:
                recv_msg(conn)
                send_msg(conn, {"ok": True})
                send_msg(conn, {"event": "status", "status": {"instruments": {}}})
        silent, _addr = listener.accept()
        with silent:
            wait_until(lambda: len(socks) == answers + 1, timeout=0.8)
            began = time.monotonic()
            cancel.set()
            socks[-1].shutdown(socket.SHUT_RDWR)
            socks[-1].close()
            thread.join(3)
            assert said == ["cancelled"] and time.monotonic() - began < 0.5
