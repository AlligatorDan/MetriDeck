"""Fixtures for service tests: a ScopeService on a FakeTransport and a raw protocol client."""
from __future__ import annotations

import socket
import time

import pytest

from freescope.fake import FakeTransport
from freescope.service.endpoint import Endpoint
from freescope.service.protocol import recv_msg, send_msg


@pytest.fixture(autouse=True)
def own_registry(tmp_path, monkeypatch):
    """A reload takes the registry's lock: no test may reach the user's registry folder."""
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(tmp_path / "instruments.json"))


@pytest.fixture
def make_service(tmp_path, monkeypatch):
    """Start ScopeServices (`make_service(factory, **kw)`); every one is stopped at teardown."""
    from freescope.service.server import ScopeService

    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path))
    started = []

    def make(factory, **kw):
        kw.setdefault("idle_s", 60)
        svc = ScopeService(factory, **kw)
        ep = svc.start()
        started.append(svc)
        return svc, ep

    yield make
    for svc in started:
        svc.stop()


@pytest.fixture
def fake_service(make_service):
    fake = FakeTransport()

    def factory(resource, ms):
        fake.closed = False              # (re)opening USB hands out the same simulated scope
        return fake

    service, endpoint = make_service(factory)
    yield service, fake, endpoint


def call(sock: socket.socket, header: dict, payload: bytes = b"", waits: list | None = None):
    """Send one request; returns (reply header, payload). Interim `waiting` messages go to `waits`."""
    send_msg(sock, header, payload)
    while True:
        reply, data = recv_msg(sock)
        if "waiting" in reply and "ok" not in reply:
            if waits is not None:
                waits.append(reply["waiting"])
            continue
        return reply, data


def hello_header(endpoint: Endpoint, **hello) -> dict:
    h = {"op": "hello", "token": endpoint.token, "name": "test", "pid": 1234, "kind": "client",
         "share": False, "resource": None, "wait_s": None, "timeout_ms": 3000}
    h.update(hello)
    return h


def connect(endpoint: Endpoint) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", endpoint.port), timeout=5)
    return s


def raw_client(endpoint: Endpoint, **hello) -> socket.socket:
    """A connected socket after a successful hello (test helper)."""
    s = connect(endpoint)
    reply, _ = call(s, hello_header(endpoint, **hello))
    assert reply.get("ok"), reply
    return s


def wait_until(pred, timeout: float = 2.0) -> None:
    """Poll a condition the service exposes no event for (state changed on another thread)."""
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.005)


@pytest.fixture
def spawn_env(tmp_path, monkeypatch):
    """Environment for tests that auto-start a real service process (fake scope, headless, short idle).

    Whatever service ends up running in tmp_path is force-stopped at teardown."""
    from freescope.service import app

    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("FREESCOPE_SERVICE_EXTRA_ARGS", "--fake --no-tray --idle-minutes 1")
    yield tmp_path
    # a racing spawn may still be starting up (a late instance finds the service gone and starts its own):
    # stop, give stragglers time to appear, and stop again until a quiet second passes
    for _ in range(5):
        app.main(["--stop", "--force"])
        time.sleep(1.0)
        if app.main(["--status"]) != 0:
            break


@pytest.fixture(scope="session", autouse=True)
def _stop_stray_services(tmp_path_factory):
    """Safety net: at session end stop any service whose endpoint lives under the test tmp dirs."""
    yield
    import os

    from freescope.service import app

    base = tmp_path_factory.getbasetemp()
    old = os.environ.get("FREESCOPE_SERVICE_DIR")
    try:
        for f in base.rglob("service.json"):
            os.environ["FREESCOPE_SERVICE_DIR"] = str(f.parent)
            try:
                app.main(["--stop", "--force"])
            except Exception:  # noqa: BLE001
                pass
            from freescope.service.launch import find_service
            if find_service(f.parent) is not None:
                import warnings
                warnings.warn(f"a test left a scope service running (endpoint {f}); not killing it",
                              RuntimeWarning)
    finally:
        if old is None:
            os.environ.pop("FREESCOPE_SERVICE_DIR", None)
        else:
            os.environ["FREESCOPE_SERVICE_DIR"] = old
