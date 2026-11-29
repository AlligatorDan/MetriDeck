import socket
import struct

import pytest

from hantek_dso2000 import DsoError, Preempted, ScopeBusy
from hantek_dso2000.service.endpoint import (Endpoint, read_endpoint, remove_endpoint, service_dir,
                                             write_endpoint)
from hantek_dso2000.service.protocol import (MAX_HEADER, error_header, raise_for, recv_header, recv_msg,
                                             recv_payload, send_msg)
from hantek_dso2000.service import protocol


def test_roundtrip_header_and_binary_payload():
    a, b = socket.socketpair()
    with a, b:
        payload = bytes(range(256)) * 40
        send_msg(a, {"op": "write_raw"}, payload)
        assert recv_msg(b) == ({"op": "write_raw"}, payload)


def test_eof_mid_frame_raises_connection_error():
    a, b = socket.socketpair()
    with b:
        with a:
            a.sendall(struct.pack(">II", 10, 0))
        with pytest.raises(ConnectionError):
            recv_msg(b)


def test_oversize_header_rejected():
    a, b = socket.socketpair()
    with a, b:
        a.sendall(struct.pack(">II", MAX_HEADER + 1, 0))
        with pytest.raises(ConnectionError):
            recv_msg(b)


def test_payload_limit_covers_the_largest_legitimate_relay():
    """The service only relays an ARB upload or one waveform packet: the limit may stay close to that."""
    import numpy as np

    from hantek_dso2000 import hardware as hw
    from hantek_dso2000.arb import arb_block
    from hantek_dso2000.service import protocol

    assert len(arb_block(np.zeros(4096, dtype=np.uint16))) < protocol.MAX_PAYLOAD
    assert hw.HEADER_LEN + hw.PACKET_PAYLOAD < protocol.MAX_PAYLOAD
    # and the limit must stay small: an unauthenticated local process announces the size, the service
    # would allocate it
    assert protocol.MAX_PAYLOAD <= 1 << 20


def test_oversize_payload_rejected_before_it_is_read():
    a, b = socket.socketpair()
    with a, b:
        a.sendall(struct.pack(">II", 4, protocol.MAX_PAYLOAD + 1) + b"{}")
        with pytest.raises(ConnectionError):
            recv_msg(b)


def test_header_and_payload_can_be_read_separately():
    a, b = socket.socketpair()
    with a, b:
        send_msg(a, {"op": "write_raw"}, b"1234")
        header, plen = recv_header(b)
        assert header == {"op": "write_raw"} and plen == 4
        assert recv_payload(b, plen) == b"1234"


def test_errors_cross_the_wire():
    holder = {"name": "pytest", "pid": 4}
    with pytest.raises(ScopeBusy) as ei:
        raise_for(error_header(ScopeBusy("x", holder=holder)))
    assert ei.value.holder == holder
    with pytest.raises(Preempted) as ei:
        raise_for(error_header(Preempted("y", by=holder)))
    assert ei.value.by == holder
    with pytest.raises(DsoError) as ei:
        raise_for({"ok": False, "error": "Weird", "message": "m"})
    assert type(ei.value) is DsoError and str(ei.value) == "m"
    assert raise_for({"ok": True}) is None


def test_endpoint_roundtrip_and_pid_guarded_remove(tmp_path):
    ep = Endpoint(port=1234, token="tok", pid=77)
    write_endpoint(ep, tmp_path)
    assert read_endpoint(tmp_path) == ep
    remove_endpoint(tmp_path, pid=78)
    assert read_endpoint(tmp_path) == ep
    remove_endpoint(tmp_path, pid=77)
    assert read_endpoint(tmp_path) is None
    (tmp_path / "service.json").write_bytes(b"{")
    assert read_endpoint(tmp_path) is None


def test_service_dir_env_override(monkeypatch, tmp_path):
    target = tmp_path / "s"
    monkeypatch.setenv("DSO_SERVICE_DIR", str(target))
    assert service_dir() == target
    assert target.is_dir()
