"""LAN scopes and supplies behind the service and beside it: whose commands reach the instrument, and what it is left
doing when a capture ends badly."""
from __future__ import annotations

import socket
import threading
import time

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import ScpiProfileDriver, make_fake_profile_driver
from metrideck.errors import DsoError, InstrumentMismatch, ScopeTimeout, ServiceGone
from metrideck.instruments.registry import InstrumentConfig
from metrideck.instruments.scpi_scopes.rigol_dho import FakeRigolDHO, RigolDHO
from metrideck.instruments.scpi_scopes.siglent_hd import FakeSiglentHD, SiglentHD
from metrideck.service import launch
from metrideck.service.client import RemoteScpiTransport
from metrideck.service.server import ScopeService
from metrideck.transport import FakeScpiTransport, TcpSocketTransport

ADDRESS = "tcp://192.0.2.88:5025"
SCOPES = {"siglent-sds800x-hd": (SiglentHD, FakeSiglentHD, ":WAVEFORM:DATA?"),
          "rigol-dho800": (RigolDHO, FakeRigolDHO, ":WAV:DATA?")}


def wait_until(condition, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.02)


@pytest.fixture
def start_service(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    running = []

    def start(model: str, handler, *, address: str = ADDRESS) -> ScopeService:
        service = ScopeService(lambda _sn, _t: FakeScpiTransport(lambda _cmd: "Hantek,DSO2D15,0,3.0"),
                               endpoint_dir=tmp_path / "svc", idle_s=60.0,
                               instruments=[InstrumentConfig("bench", model, address=address)],
                               open_fluke_link=lambda cfg: FakeScpiTransport(handler, resource_name=cfg.endpoint))
        service.start()
        running.append(service)
        return service

    yield start
    for service in running:
        service.stop()


# ---- what a capture that ends badly leaves behind ----

@pytest.mark.parametrize("model", SCOPES)
@pytest.mark.parametrize("how", ["killed", "override"])
def test_the_service_starts_a_scope_again_that_a_capture_had_stopped(start_service, model, how):
    driver, simulator, read = SCOPES[model]
    sim, stopped = simulator(points=4000), []

    def handler(cmd):
        if cmd.strip().upper() == read and not stopped:
            stopped.append(not sim.running)
            if how == "killed":
                scope.transport.abandon()
            else:
                other = RemoteScpiTransport.connect(service.endpoint, "bench", kind="gui")
                threading.Thread(target=lambda: (other.override(), other.close()), daemon=True).start()
                wait_until(lambda: service._slots["bench"].broker.holder is None)
        return sim.handle(cmd)

    service = start_service(model, handler)
    scope = driver.open(ADDRESS, instrument_id="bench", options={"chunk_points": 1000})
    with pytest.raises(DsoError):
        scope.capture(channels=[1])
    assert stopped == [True]
    wait_until(lambda: sim.running)
    scope.close()


def test_a_finished_capture_leaves_nothing_for_the_service_to_send(start_service):
    sim, log = FakeSiglentHD(points=2000), []

    def handler(cmd):
        log.append(cmd)
        return sim.handle(cmd)

    start_service("siglent-sds800x-hd", handler)
    with SiglentHD.open(ADDRESS, instrument_id="bench") as scope:
        scope.capture(channels=[1])
        scope.stop()
    assert log.count(":TRIGger:RUN") == 1 and not sim.running


def test_the_service_promises_nothing_for_a_supply(start_service):
    """Or a program that does not control it could leave a command behind."""
    sim = make_fake_profile_driver(REGISTRY.get("siglent-spd3303x").profile)
    start_service("siglent-spd3303x", sim.transport.query)
    link = RemoteScpiTransport.connect(launch.find_service(), "bench")
    with link.hold(), pytest.raises(DsoError, match="supply"):
        link.on_release("OUTPut CH1,ON")
    link.close()


# ---- who talks to it ----

@pytest.mark.parametrize("model", SCOPES)
def test_a_scope_opened_before_the_service_goes_through_it_once_it_runs(start_service, loopback_scpi_server, model):
    driver, simulator, _read = SCOPES[model]
    sim = simulator(points=1000)
    with loopback_scpi_server(sim.handle) as server:
        address = f"tcp://127.0.0.1:{server.port}"
        with driver.open(address, instrument_id="bench", timeout_ms=1000) as scope:
            direct = scope.transport
            assert isinstance(direct, TcpSocketTransport)
            start_service(model, sim.handle, address=address)
            scope.capture(channels=[1])
            assert isinstance(scope.transport, RemoteScpiTransport) and direct._closed


def test_a_supply_opened_before_the_service_goes_through_it_unless_it_left_something_on(start_service,
                                                                                        loopback_scpi_server):
    sim = make_fake_profile_driver(REGISTRY.get("siglent-spd3303x").profile)
    handle = sim.transport._handler
    with loopback_scpi_server(handle) as server:
        address = f"tcp://127.0.0.1:{server.port}"

        def opened():
            return ScpiProfileDriver.open(REGISTRY.get("siglent-spd3303x").profile, address, instrument_id="bench",
                                          timeout_ms=1000)

        idle, busy = opened(), opened()
        busy.set_output("CH1", True)
        start_service("siglent-spd3303x", handle, address=address)
        idle.read_output("CH1")
        assert isinstance(idle.transport, RemoteScpiTransport)
        busy.set_voltage("CH1", 2.0)
        assert isinstance(busy.transport, TcpSocketTransport), "nobody else answers for the output it left on"
        busy.set_output("CH1", False)
        busy.set_voltage("CH1", 1.0)
        assert isinstance(busy.transport, RemoteScpiTransport)
        idle.close()
        busy.close()


def test_a_scope_is_not_taken_for_another_one_of_the_same_name(start_service):
    start_service("siglent-sds800x-hd", FakeSiglentHD().handle)
    with pytest.raises(InstrumentMismatch):
        SiglentHD.open("tcp://192.0.2.99:5025", instrument_id="bench")


def test_a_scope_is_not_opened_past_a_service_that_does_not_answer(start_service, monkeypatch):
    start_service("siglent-sds800x-hd", FakeSiglentHD().handle)
    monkeypatch.setattr(launch, "fetch_status", lambda *_a, **_k: None)
    with pytest.raises(ServiceGone):
        SiglentHD.open(ADDRESS, instrument_id="bench")


# ---- what it says ----

def test_a_late_newline_after_a_block_is_not_the_next_answer():
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = server.accept()
        with conn:
            conn.recv(100)
            conn.sendall(b"#14abcd")
            time.sleep(0.1)
            conn.sendall(b"\n\n")
            conn.recv(100)
            conn.sendall(b"1.5\n")
            conn.recv(100)

    threading.Thread(target=serve, daemon=True).start()
    link = TcpSocketTransport.open(f"tcp://127.0.0.1:{server.getsockname()[1]}", timeout_ms=2000)
    try:
        assert link.query_binary("DATA?") == b"abcd"
        time.sleep(0.2)
        assert link.query("SCAL?") == "1.5"
    finally:
        link.close()
        server.close()


@pytest.mark.parametrize("model,question,waiting", [("siglent-sds800x-hd", ":TRIGGER:STATUS?", "Ready"),
                                                    ("siglent-sds800x-hd", ":TRIGGER:STATUS?", "Arm"),
                                                    ("rigol-dho800", ":TRIG:STAT?", "WAIT")])
def test_a_scope_that_waits_for_a_trigger_is_stopped_and_its_record_is_an_old_one(model, question, waiting):
    driver, simulator, _read = SCOPES[model]
    sim = simulator(points=2000)
    transport = FakeScpiTransport(lambda cmd: waiting if cmd.strip().upper() == question and sim.running
                                  else sim.handle(cmd))
    with driver(transport) as scope:
        capture = scope.capture(channels=[1])
    assert any(cmd.upper().endswith("STOP") for cmd in transport.commands) and sim.running
    assert capture.fresh is False


@pytest.mark.parametrize("model", SCOPES)
def test_the_settings_of_a_scope_that_does_not_answer_are_an_error(model):
    driver, simulator, _read = SCOPES[model]
    sim = simulator()

    def handler(cmd):
        if "EDGE" in cmd.upper():
            raise ScopeTimeout("no answer")
        return sim.handle(cmd)

    with driver(FakeScpiTransport(handler)) as scope:
        with pytest.raises(ScopeTimeout):
            scope.settings()
        capture, settings = scope.capture_with_settings(channels=[1])       # the capture is not lost with them
    assert 1 in capture.traces and "no answer" in settings["Settings not read"]


@pytest.mark.parametrize("model", SCOPES)
def test_a_setting_that_makes_no_sense_is_left_out(model):
    driver, simulator, _read = SCOPES[model]
    sim = simulator()
    with driver(FakeScpiTransport(lambda cmd: "what?" if cmd.upper().startswith(":TIM") else sim.handle(cmd))) as scope:
        settings = scope.settings()
    assert ":TIMebase:SCALe" not in settings and ":TRIGger:MODE" in settings


# ---- closing the app ----

def test_a_frame_that_was_to_be_saved_is_saved_when_the_panel_closes(qtbot, tmp_path):
    """Save frame during a Live read waits its turn behind it; closing then threw it away without a word."""
    pytest.importorskip("PySide6")
    from metrideck.desk.library import Library
    from metrideck.desk.scpi_scope_panel import ScpiScopePanel

    sim, reading, go_on = FakeSiglentHD(points=1000), threading.Event(), threading.Event()
    hold = []

    def handler(cmd):
        if hold and cmd.upper() == ":WAVEFORM:DATA?":
            reading.set()
            go_on.wait(10)
        return sim.handle(cmd)

    library = Library(tmp_path / "lib")
    panel = ScpiScopePanel(InstrumentConfig("sds", "siglent-sds800x-hd", address=ADDRESS), library,
                           driver=SiglentHD(FakeScpiTransport(handler)))
    qtbot.addWidget(panel)
    saved, finished = [], []
    panel.capture_saved.connect(saved.append)
    panel.saves_finished.connect(lambda: finished.append(True))
    panel.request_capture()
    qtbot.waitUntil(lambda: len(saved) == 1 and not panel.saves_pending(), timeout=5000)
    finished.clear()
    hold.append(True)
    panel.live_button.setChecked(True)
    assert reading.wait(5)
    panel.request_save_current_frame()
    assert panel.shutdown() is False
    go_on.set()
    qtbot.waitUntil(lambda: bool(finished), timeout=5000)
    assert panel.shutdown() is True
    assert len(library.list_captures()) == 2
