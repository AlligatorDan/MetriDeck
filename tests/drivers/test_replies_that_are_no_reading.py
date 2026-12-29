"""What an instrument sends when something is wrong is an error or no reading, and never a value."""
from __future__ import annotations

import sys

import pytest
import yaml

from metrideck.drivers import loader
from metrideck.drivers.scpi_profile import CommandSpec, load_profile_file, parse_profile_dict, parse_scpi_measurement
from metrideck.errors import DsoError, ProtocolError
from metrideck.instruments.scpi_scopes.base import parse_scpi_float
from metrideck.instruments.scpi_scopes.rigol_dho import FakeRigolDHO, RigolDHO, decode_rigol_samples, parse_rigol_preamble
from metrideck.instruments.scpi_scopes.siglent_hd import (FakeSiglentHD, SiglentHD, WaveDesc, decode_siglent_samples,
                                                          pack_wavedesc, parse_wavedesc)
from metrideck.transport import FakeScpiTransport, SerialScpiTransport, TcpSocketTransport, parse_ieee_block

from test_transports import _SlowSerial, _start_loopback_scpi_server


def _read(reply: str, **spec):
    return parse_scpi_measurement(reply, CommandSpec(query="MEAS?", **spec))


# ---- readings of a profile --------------------------------------------------------------------------------------
@pytest.mark.parametrize("reply, unit, value", [
    ("3.301", "V", 3.301), ("3301 mV", "V", 3.301), ("3.301 V", "mV", 3301.0), ("CH1:VOLT 5.0", "V", 5.0),
    ("1.2 kOhm", "Ohm", 1200.0), ("1500 rpm", "rpm", 1500.0), ("25.0", "", 25.0)])
def test_a_reading_is_in_the_unit_of_the_profile(reply, unit, value):
    assert _read(reply, unit=unit).value == pytest.approx(value)


@pytest.mark.parametrize("reply", ["", "ERR 5", "-113,\"Undefined header\"", "1.0,2.0", "OVERLOAD"])
def test_what_is_not_a_reading_is_an_error(reply):
    with pytest.raises(ProtocolError):
        _read(reply, unit="V")


def test_a_reading_in_another_quantity_is_refused():
    with pytest.raises(ProtocolError, match="is in A, not in V"):
        _read("1.5 A", unit="V")


@pytest.mark.parametrize("reply, overload", [("9.9E37", True), ("-9.9E+37", True), ("9.91E37", False)])
def test_scpis_words_for_infinite_and_for_no_number(reply, overload):
    reading = _read(reply, unit="V", overload_threshold=None)
    assert reading.value is None and reading.overload is overload


def test_a_profile_can_still_pick_its_number():
    assert _read("+5.0,+1.2,CC", unit="A", regex=r",([^,]+),").value == 1.2
    assert _read("1000000 Hz", unit="Hz", scale=1e-3).value == pytest.approx(1000.0)


def test_a_limit_of_true_is_not_one_volt():
    supply = yaml.safe_load((loader._BUNDLED_PROFILES_DIR / "siglent_spd3303x.yaml").read_text(encoding="utf-8"))
    supply["limits"]["CH1"]["v_max"] = True
    with pytest.raises(ValueError, match="must be a number"):
        parse_profile_dict(supply, source="test")


def test_a_key_that_stands_twice_in_a_profile_is_refused(tmp_path):
    """YAML keeps the last one: a second `limits:` replaced the first."""
    path = tmp_path / "psu.yaml"
    path.write_text("id: psu\nlimits: {CH1: {v_max: 5}}\nlimits: {CH1: {v_max: 50}}\n", encoding="utf-8")
    with pytest.raises(Exception, match="'limits' twice"):
        load_profile_file(path)


# ---- scopes -----------------------------------------------------------------------------------------------------
def test_the_scale_of_a_scope_is_in_volts():
    assert parse_scpi_float("C1:VDIV 500mV") == pytest.approx(0.5)
    for reply in ("CH1", "9.9E37", "nan", "1.0,2.0", "ERR 113"):
        with pytest.raises(ProtocolError):
            parse_scpi_float(reply)


def test_samples_without_a_description_are_refused():
    with pytest.raises(ProtocolError, match="no Siglent WAVEDESC"):
        parse_wavedesc(b"\0" * 400)


@pytest.mark.parametrize("field", range(4, 10))
def test_a_preamble_without_a_scale_is_refused(field):
    parts = "1,0,1000,1,1e-6,0,0,1e-3,0,32768".split(",")
    parts[field] = "9.9E37"
    with pytest.raises(ProtocolError):
        parse_rigol_preamble(",".join(parts))


def test_half_a_sample_is_an_error():
    desc = parse_wavedesc(pack_wavedesc(WaveDesc(1, 0, 3, 0, 1, 1.0, 0.0, 7680.0, 12, 1e-6, 1e-4, 1.0)))
    with pytest.raises(ProtocolError, match="odd number"):
        decode_siglent_samples(b"\0" * 5, desc)
    with pytest.raises(ProtocolError, match="odd number"):
        decode_rigol_samples(b"\0" * 5, parse_rigol_preamble("1,0,3,1,1e-6,0,0,1e-3,0,32768"))


@pytest.mark.parametrize("scope, sim, asked, sends", [
    (SiglentHD, FakeSiglentHD, {"width": "WORD"}, ":WAVeform:WIDTh BYTE"),
    (RigolDHO, FakeRigolDHO, {"form": "WORD"}, ":WAV:FORM BYTE")])
def test_a_scope_that_sends_bytes_when_asked_for_words(scope, sim, asked, sends):
    """What it says it sends counts. Read as words, two samples would be one, and half of the record noise."""
    instrument = sim(channel_count=4, points=3000)
    word = sends.replace("BYTE", "WORD")
    transport = FakeScpiTransport(lambda cmd: instrument.handle(sends if cmd == word else cmd))
    with scope(transport, channel_count=4, chunk_points=1000) as opened:
        capture = opened.capture(channels=[1], **asked)
    assert word in transport.commands
    assert len(capture.ch1.volts) == 3000 and capture.ch1.vpp() == pytest.approx(2.0, abs=0.2)


# ---- blocks -------------------------------------------------------------------------------------------------------
def test_text_in_place_of_a_block_is_refused_with_its_words():
    with pytest.raises(ProtocolError, match="Undefined header"):
        parse_ieee_block(b"-113,\"Undefined header\"\n")
    with pytest.raises(ProtocolError, match="goes on after the 4 bytes"):
        parse_ieee_block(b"#14ABCDEF\n")


def _tcp(replies):
    return _start_loopback_scpi_server(lambda cmd: replies.get(cmd))


def test_over_tcp_text_and_a_block_that_is_too_long_are_errors():
    host, port, stop, thread = _tcp({"TEXT?": b"-113,\"Undefined header\"\n", "LONG?": b"#14ABCDEF\n", "OK?": b"#14ABCD\n"})
    try:
        transport = TcpSocketTransport.open(f"tcp://{host}:{port}", timeout_ms=1000)
        with pytest.raises(ProtocolError, match="Undefined header"):
            transport.query_binary("TEXT?")
        with pytest.raises(ProtocolError, match="goes on after"):
            transport.query_binary("LONG?")
        assert transport.query_binary("OK?") == b"ABCD"         # a connection of its own: nothing left of the one before
        transport.close()
    finally:
        stop.set()
        thread.join(2)


class _Answers(_SlowSerial):
    """Answers each command with the next of `replies`, at once."""

    def __init__(self, *replies: bytes) -> None:
        super().__init__(None)
        self.replies = list(replies)

    def write(self, data: bytes) -> int:
        self.sent.append(data)
        self._rx += self.IDN if data == b"*IDN?\n" else self.replies.pop(0)
        return len(data)


def _serial(monkeypatch, port) -> SerialScpiTransport:
    monkeypatch.setitem(sys.modules, "serial", type("M", (), {"Serial": staticmethod(lambda: port)}))
    return SerialScpiTransport.open("COM9", timeout_ms=300)


def test_over_a_serial_port_too(monkeypatch):
    transport = _serial(monkeypatch, _Answers(b"-113,\"Undefined header\"\n", b"#14ABCDEF\n", b"\n#14ABCD\n", b"3.3\n"))
    with pytest.raises(ProtocolError, match="Undefined header"):
        transport.query_binary("DATA?")
    with pytest.raises(ProtocolError, match="goes on after"):
        transport.query_binary("DATA?")
    assert transport.query_binary("DATA?") == b"ABCD"           # after a line end of the reply before
    assert transport.query("VOLT?") == "3.3"
    transport.close()


def test_the_fake_is_no_more_lenient():
    with pytest.raises(DsoError):
        FakeScpiTransport(lambda _cmd: "no block").query_binary("DATA?")
