"""The engine's one conversation with an instrument: opened only on purpose, checked every time, dropped on
any doubt."""
from __future__ import annotations

import socket
import threading

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, InstrumentMismatch, ScopeTimeout
from metrideck.outputs.link import LinkLost, ProtectedLink
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument
from metrideck.transport import TcpSocketTransport

SPD = REGISTRY.get("siglent-spd3303x").profile


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


def _link(sim: SimInstrument, **kw) -> ProtectedLink:
    clock = Clock()
    return ProtectedLink(sim.connect, compiled(sim.profile), clock=clock, sleep=clock.sleep, **kw)


def test_it_is_opened_only_on_purpose_and_checks_the_identity():
    sim = SimInstrument(SPD)
    link = _link(sim)
    assert not link.is_open
    with pytest.raises(LinkLost):
        link.query("SYSTem:STATus?")
    assert sim.trace == []                  # nothing was sent: no hidden connection
    link.open()
    assert link.is_open and link.generation == 1 and "SPD3303" in link.identity


def test_the_wrong_instrument_is_refused_and_left_closed():
    sim = SimInstrument(SPD, idn="Rigol Technologies,DP832,DP8A1,00.01")
    link = _link(sim)
    with pytest.raises(InstrumentMismatch):
        link.open()
    assert not link.is_open and link.identity is None


def test_another_unit_of_the_same_model_is_not_the_instrument_it_was():
    sim = SimInstrument(SPD)
    link = _link(sim)
    link.open()
    link.drop("test")
    sim.replace_unit(serial="SIM-002")
    with pytest.raises(InstrumentMismatch, match="SIM-002"):
        link.open()
    assert link.identity is None            # the old identity is not kept for a link that is not open


def test_an_expected_identity_from_an_earlier_run_is_held_to():
    sim = SimInstrument(SPD)
    with pytest.raises(InstrumentMismatch):
        _link(sim, expected_identity="Siglent Technologies,SPD3303X-E,OTHER,1.01.01-fake").open()


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_failed_write_drops_the_link_and_may_have_arrived(when):
    sim = SimInstrument(SPD)
    link = _link(sim)
    link.open()
    sim.fail("OUTPut CH1,ON", when=when, exc=DsoError("reset"))
    with pytest.raises(LinkLost) as caught:
        link.write("OUTPut CH1,ON")
    assert caught.value.may_have_arrived and not link.is_open
    assert link.dropped_at == link._clock()
    with pytest.raises(LinkLost):
        link.write("OUTPut CH1,OFF")        # never on a connection opened behind the engine's back


def test_an_interrupted_query_drops_the_link_and_its_late_reply_reaches_nobody():
    sim = SimInstrument(SPD)
    link = _link(sim)
    link.open()
    link.write("OUTPut CH1,ON")
    sim.fail("SYSTem:STATus?", when="reply", exc=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        link.query("SYSTem:STATus?")
    assert not link.is_open
    link.open()
    assert link.generation == 2
    assert link.query("CH2:VOLTage?") == "5.0000"       # not the status register meant for the old one


def test_a_timeout_is_a_lost_link_not_an_answer():
    sim = SimInstrument(SPD)
    link = _link(sim)
    link.open()
    with pytest.raises(LinkLost) as caught:
        link.query("BOGUS?")
    assert isinstance(caught.value.__cause__, ScopeTimeout) and not link.is_open


class _SharedBuffer:
    """A serial-like port whose input buffer survives closing and opening it again."""

    def __init__(self, sim: SimInstrument) -> None:
        self.sim, self.stale = sim, ["0x0010"]

    def __call__(self):
        conn = self.sim.connect()
        conn.replies.extend(self.stale)
        self.stale = []
        return conn


def test_opening_gets_back_in_step_past_a_reply_that_was_still_on_its_way():
    sim = SimInstrument(SPD)
    clock = Clock()
    link = ProtectedLink(_SharedBuffer(sim), compiled(SPD), clock=clock, sleep=clock.sleep)
    link.open()
    assert "SPD3303" in link.identity
    assert link.query("CH1:VOLTage?") == "5.0000"


def test_it_waits_out_the_profiles_pacing():
    sim = SimInstrument(SPD)
    link = _link(sim)
    link.open()
    t0 = link._clock()
    link.query("CH1:VOLTage?")
    link.query("CH1:VOLTage?")
    assert link._clock() - t0 >= 2 * SPD.pacing_ms / 1000.0 - 1e-9


def _server(replies: dict[str, str], *, close_after: int):
    """A one-shot TCP instrument: answers `close_after` lines, then hangs up. Counts connections."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    accepted = []

    def run() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            accepted.append(conn)
            buf, answered = b"", 0
            while answered < close_after:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    reply = replies.get(line.decode().strip())
                    if reply is not None:
                        conn.sendall(reply.encode() + b"\n")
                    answered += 1
            conn.close()

    threading.Thread(target=run, daemon=True).start()
    return srv, accepted


def test_a_tcp_instrument_that_hangs_up_is_not_called_back_behind_the_engines_back():
    srv, accepted = _server({"*IDN?": "Siglent Technologies,SPD3303X-E,SIM-001,1"}, close_after=2)
    try:
        address = f"127.0.0.1:{srv.getsockname()[1]}"
        link = ProtectedLink(lambda: TcpSocketTransport.open(address, timeout_ms=500), compiled(SPD))
        link.open()                     # (asks twice who it is, the first time)
        with pytest.raises(LinkLost):
            link.query("SYSTem:STATus?")
        with pytest.raises(LinkLost):
            link.query("SYSTem:STATus?")
        assert len(accepted) == 1
    finally:
        srv.close()
