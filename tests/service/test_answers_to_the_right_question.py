"""An answer is never taken for that to another question, and nothing a client sends or leaves behind stops the service."""
from __future__ import annotations

import os
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from metrideck.errors import DsoError, ScopeTimeout
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.service import app
from metrideck.service.client import RemoteScpiTransport, RemoteTransport
from metrideck.service.endpoint import Endpoint, try_lock_file, unlock_file, write_endpoint
from metrideck.service.guard import TransferGuard
from metrideck.service.protocol import MAX_PAYLOAD, send_msg
from metrideck.transport import FakeScpiTransport

from .conftest import call, connect, hello_header, raw_client


# ---- a reply that nobody has read ------------------------------------------------------------------------------------
def test_an_unread_reply_is_not_the_answer_to_the_next_question():
    guard = TransferGuard(FakeTransport())
    guard.write("*IDN?")
    assert float(guard.query(":TIMebase:SCALe?")) > 0
    assert "DSO2D15" in guard.query("*IDN?") or "FAKE" in guard.query("*IDN?")


@pytest.mark.parametrize("borrow, baseline", [(":ACQuire:POINts 40000", "baseline_depth"), (":MEASure:ENABle ON", "baseline_panel")])
def test_nor_the_setting_that_is_put_back_later(borrow, baseline):
    expected = TransferGuard(FakeTransport())
    expected.write(borrow)
    guard = TransferGuard(FakeTransport())
    guard.write(":TIMebase:SCALe?")
    guard.write(borrow)
    assert getattr(guard, baseline) == getattr(expected, baseline) is not None


# ---- what a client may send ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("token", ["schl\u00fcssel", "\ud83d\ude00", 5, None, ["a"]])
def test_a_token_of_any_kind_is_answered(fake_service, token):
    _service, _fake, endpoint = fake_service
    with connect(endpoint) as sock:
        reply, _ = call(sock, hello_header(endpoint, token=token))
    assert reply["ok"] is False and "token" in reply["message"]


@pytest.mark.parametrize("ms", [-5, 0.2, "soon", True, 1e12])
def test_a_timeout_that_is_none(fake_service, ms):
    _service, _fake, endpoint = fake_service
    with connect(endpoint) as sock:
        reply, _ = call(sock, hello_header(endpoint, timeout_ms=ms))
        assert reply["ok"] is False and "timeout" in reply["message"]
    with raw_client(endpoint) as sock:
        reply, _ = call(sock, {"op": "timeout", "ms": ms})
        assert reply["ok"] is False and "timeout" in reply["message"]
        assert call(sock, {"op": "query", "cmd": "*IDN?"})[0]["ok"], "the connection goes on with the one it had"


def test_a_reply_that_is_too_large_is_an_error_and_not_the_end(make_service):
    big = MAX_PAYLOAD + 1
    scope = FakeScpiTransport(lambda cmd: b"#6%06d" % big + b"\0" * big if cmd == "BIG?" else b"#14ABCD" if cmd == "OK?" else "x")
    _svc, endpoint = make_service(lambda r, ms: FakeTransport(), open_fluke_link=lambda config: scope, instruments=[
        HANTEK, InstrumentConfig("dmm1", "siglent-sdm3045x", address="tcp://127.0.0.1:5025")])
    remote = RemoteScpiTransport.connect(endpoint, "dmm1", share=True, timeout_ms=2000)
    try:
        with pytest.raises(DsoError, match="ask for less at a time"):
            remote.query_binary("BIG?")
        assert remote.query_binary("OK?") == b"ABCD" and remote.service_lost is None
    finally:
        remote.close()


def test_a_client_knows_why_its_connection_is_gone():
    remote = RemoteScpiTransport(SimpleNamespace(lost="the service was stopped", taken_over="taken by MetriDeck", usable=False),
                                 instrument_id="psu")
    assert (remote.lost, remote.service_lost, remote.service_taken_over) == (True, "the service was stopped", "taken by MetriDeck")


# ---- after a Ctrl+C --------------------------------------------------------------------------------------------------------
def test_an_answer_that_is_still_owed_does_not_use_up_more_than_the_deadline(fake_service):
    """A Safe State with 0.3 s waited many seconds for the answer to the question before it."""
    service, _fake, endpoint = fake_service
    client = RemoteTransport.connect(endpoint, name="A")
    with service._usb_mutex:                                # the instrument is slow
        send_msg(client._sock, {"op": "query", "cmd": "*IDN?"})
        client._reply_owed = True
        begun = time.perf_counter()
        with pytest.raises(ScopeTimeout, match="before this one"):
            client._request({"op": "status"}, total_s=0.3)
        assert time.perf_counter() - begun < 1.5
    client.close()


def test_a_wait_for_the_instrument_that_was_interrupted_leaves_nothing(fake_service, monkeypatch):
    _service, _fake, endpoint = fake_service
    client = RemoteTransport.connect(endpoint, name="A")

    def ctrl_c(_timeout=None):
        raise KeyboardInterrupt
    client._acquiring = True                                # as if another thread were taking it
    monkeypatch.setattr(client._state, "wait", ctrl_c)
    with pytest.raises(KeyboardInterrupt), client.hold():
        pass
    client._acquiring = False
    assert not client._acquiring
    with client.hold():
        assert client.query("*IDN?")
    client.close()


# ---- the end of a connection, and of the service ------------------------------------------------------------------------------
def test_a_slot_does_not_wait_for_a_connection_that_ended_badly(fake_service, monkeypatch):
    service, _fake, _endpoint = fake_service
    gone = []

    def fails(_conn):
        raise RuntimeError("disk full")
    monkeypatch.setattr(service._boards, "gone", fails)
    conn = SimpleNamespace(client=1, out_session=None, apart=False, io=object(), slot=SimpleNamespace(detach=lambda: gone.append(1)))
    with pytest.raises(RuntimeError):
        service._disconnect(conn)
    assert gone == [1]


def test_whoever_connects_as_the_idle_time_ends_is_not_cut_off(fake_service):
    service, _fake, endpoint = fake_service
    fired = service._idle
    with raw_client(endpoint) as sock:
        service.stop(idle=fired)
        assert not service.is_stopped() and call(sock, {"op": "query", "cmd": "*IDN?"})[0]["ok"]
    service.stop(idle=threading.Timer(1, print))            # not the one that counts
    assert not service.is_stopped()


def test_whoever_is_just_saying_hello_as_the_idle_time_ends_is_waited_for(fake_service):
    service, _fake, _endpoint = fake_service
    service._pending.add(connecting := object())
    fired = service._idle
    service._idle_fire(fired)
    assert not service.is_stopped() and service._idle is not fired
    service._pending.discard(connecting)
    assert not service.is_stopped()


@pytest.fixture
def program_goes_on(monkeypatch):
    """The service is in a program that does not end with it, such as the demo."""
    monkeypatch.setattr(app, "_process_waiter", lambda pid: lambda seconds: bool(time.sleep(seconds)))
    monkeypatch.setattr(app, "_PROGRAM_GOES_ON_S", 0.4)


def test_stop_does_not_wait_for_a_program_that_goes_on(make_service, program_goes_on, capsys):
    """`metrideck service --stop` waited for the demo to be closed."""
    service, _endpoint = make_service(lambda r, ms: FakeTransport())
    begun = time.monotonic()
    assert app.main(["--stop"]) == 0
    assert time.monotonic() - begun < 5 and service.is_stopped()
    assert "the program it was in goes on" in capsys.readouterr().err


def test_a_service_that_still_has_its_lock_is_not_over(tmp_path):
    assert app._over(tmp_path)
    with open(tmp_path / "service.lock", "a+b") as lock:
        assert try_lock_file(lock)
        assert not app._over(tmp_path)
        unlock_file(lock)
    assert app._over(tmp_path)
    write_endpoint(Endpoint(1, "t", os.getpid()), tmp_path)
    assert not app._over(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="on Windows the user's own folder keeps others out")
def test_nobody_else_can_read_the_token(tmp_path):
    before = os.umask(0)
    try:
        write_endpoint(Endpoint(1, "secret", os.getpid()), tmp_path)
    finally:
        os.umask(before)
    assert stat.S_IMODE((tmp_path / "service.json").stat().st_mode) == 0o600
