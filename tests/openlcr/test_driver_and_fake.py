"""Unit tests for OpenLCR driver, SerialOpenLcrLink, FakeLCR physics, and RemoteOpenLcrLink."""
from __future__ import annotations

import builtins
import io
import sys
import types
from pathlib import Path

import pytest

from metrideck.errors import ProtocolError, ScopeTimeout
from metrideck.instruments.openlcr import (
    BAUD,
    CapacitorDut,
    FakeLCR,
    FakeLCRLink,
    InductorDut,
    OpenFixtureDut,
    OpenLCR,
    OpenLcrError,
    RemoteOpenLcrLink,
    ResistorDut,
    SerialOpenLcrLink,
)


class _MockSerialPort:
    """In-memory pyserial.Serial stand-in recording writes and serving queued responses."""

    def __init__(self, responses: list[bytes], **kwargs):
        self.kwargs = kwargs
        self.timeout = kwargs.get("timeout", 3.0)
        self.write_timeout = kwargs.get("write_timeout", 3.0)
        self.dtr = False
        self.closed = False
        self.reset_called = 0
        self.writes: list[bytes] = []
        self._buf = bytearray(b"".join(responses))

    def reset_input_buffer(self) -> None:
        self.reset_called += 1

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def read_until(self, expected: bytes = b"\n") -> bytes:
        idx = self._buf.find(expected)
        if idx == -1:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        end = idx + len(expected)
        out = bytes(self._buf[:end])
        del self._buf[:end]
        return out

    def read(self, size: int = 1) -> bytes:
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        self.closed = True


def _install_fake_serial(monkeypatch: pytest.MonkeyPatch, responses: list[bytes]) -> list[_MockSerialPort]:
    created: list[_MockSerialPort] = []

    class _SerialException(Exception):
        pass

    def _serial_factory(port: str, **kwargs):
        inst = _MockSerialPort(responses, port=port, **kwargs)
        created.append(inst)
        return inst

    fake_mod = types.SimpleNamespace(
        Serial=_serial_factory,
        SerialException=_SerialException,
        EIGHTBITS=8,
        PARITY_NONE="N",
        STOPBITS_ONE=1,
    )
    monkeypatch.setitem(sys.modules, "serial", fake_mod)
    return created


def test_serial_link_handshake_and_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    bmp = b"BM" + b"\x00" * 16
    responses = [
        b"FNIRSI,LC1020E,0,OpenLCR v1.0.0\r\n",
        b"1\r\n",
        f"##OLCR-BMP {len(bmp)}##\r\n".encode("ascii"),
        bmp,
        b"##OLCR-BMP-END##\r\n",
        b"##OLCR-LOG-BEGIN##\r\n",
        b"##OLCR-LOG-END##\r\n",
    ]
    created = _install_fake_serial(monkeypatch, responses)

    link = SerialOpenLcrLink("COM7", timeout_s=2.0)
    ident = link.open()
    assert ident.model == "LC1020E"
    ser = created[0]
    assert ser.kwargs["baudrate"] == BAUD
    assert ser.kwargs["bytesize"] == 8
    assert ser.kwargs["parity"] == "N"
    assert ser.kwargs["stopbits"] == 1
    assert ser.dtr is True
    assert ser.reset_called == 1

    with OpenLCR(link) as lcr:
        assert lcr.opc() is True
        assert lcr.screenshot_bmp() == bmp
        assert lcr.export_log() == []

    assert ser.closed is True
    assert ser.writes == [b"*IDN?\n", b"*OPC?\n", b"SCREEN?\n", b"LOG?\n"]


def test_serial_link_closes_port_on_handshake_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _install_fake_serial(monkeypatch, [b""])
    link = SerialOpenLcrLink("COM7", timeout_s=1.0)
    with pytest.raises(ScopeTimeout):
        link.open()
    assert created[0].closed is True

    created_bad = _install_fake_serial(monkeypatch, [b"UNKNOWN,METER,1,1.0\r\n"])
    link2 = SerialOpenLcrLink("COM7", timeout_s=1.0)
    with pytest.raises(ProtocolError):
        link2.open()
    assert created_bad[0].closed is True


def test_fake_lcr_capacitor_physics_and_duts() -> None:
    with FakeLCR(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45, esl_h=20e-9)) as lcr:
        assert lcr.identity.model == "LC1020E"
        assert lcr.opc() is True
        assert lcr.check_error() == (0, "No error")

        lcr.set_sec("ESR")
        lcr.set_freq(100)
        r100 = lcr.measure()
        lcr.set_freq(100000)
        r100k = lcr.measure()

        assert r100.is_stable
        assert r100.param == "C"
        assert r100.sec_param == "ESR"
        assert r100.sec_value == pytest.approx(0.45, rel=1e-4)
        assert r100k.sec_value == pytest.approx(0.45, rel=1e-4)
        assert r100.z_ohm is not None and r100k.z_ohm is not None
        assert r100k.z_ohm < r100.z_ohm
        assert r100.theta_deg is not None and r100k.theta_deg is not None
        assert r100.theta_deg < r100k.theta_deg <= 0.0

    with FakeLCR(ResistorDut(10.1858)) as lcr_r:
        rr = lcr_r.measure()
        assert rr.param == "R"
        assert rr.value == pytest.approx(10.1858, rel=1e-4)

    with FakeLCR(InductorDut(100e-6, 0.8)) as lcr_l:
        rl = lcr_l.measure()
        assert rl.param == "L"
        assert rl.value == pytest.approx(100e-6, rel=1e-3)

    with FakeLCR(OpenFixtureDut()) as lcr_open:
        ro = lcr_open.measure()
        assert ro.is_open
        assert ro.value is None
        assert ro.z_ohm is None


def test_fake_lcr_bias_06v_constraint_and_preserved_restore() -> None:
    link = FakeLCRLink(ResistorDut(100.0))
    with OpenLCR(link) as lcr:
        lcr.set_bias(False)
        assert lcr.set_level(0.6) == pytest.approx(0.6)
        lcr.set_func("R")
        lcr.set_freq("1K")

        with lcr.preserved():
            lcr.set_bias(True)
            assert lcr.config().level_v == pytest.approx(0.3)
            with pytest.raises(OpenLcrError) as exc_info:
                lcr.set_level(0.6)
            assert exc_info.value.code == -221

            lcr.set_freq("100K")
            lcr.set_func("Z")

        restored = lcr.config()
        assert restored.bias is False
        assert restored.level_v == pytest.approx(0.6)
        assert restored.freq_hz == 1000
        assert restored.func == "R"
        assert lcr.check_error() == (0, "No error")


def test_fake_lcr_hold_error_screen_and_exports() -> None:
    link = FakeLCRLink(ResistorDut(50.0))
    with OpenLCR(link) as lcr:
        link.force_hold = True
        with pytest.raises(OpenLcrError) as exc_info:
            lcr.measure_stable()
        assert exc_info.value.code == -221
        assert lcr.check_error()[0] == -221
        link.force_hold = False

        bmp = lcr.screenshot_bmp()
        assert bmp.startswith(b"BM")
        assert len(bmp) == 153666

        link.write("REC 1")
        lcr.measure()
        assert len(lcr.export_log()) == 1
        link.write("LOG:CLEAR")
        assert lcr.export_log() == []

        link.match_rows.append("1,5.00000e+01,Ohm,")
        assert len(lcr.export_match()) == 1

        link.hist_rows.append("0.5,R,1000,50.0,49.9,50.1,Ohm,0")
        assert len(lcr.export_hist("1MIN")) == 1
        with pytest.raises(ValueError):
            lcr.export_hist("BAD_SPAN")


def test_remote_link_rpc_ops() -> None:
    calls: list[tuple[dict, float | None]] = []

    class _FakeTransport:
        lost = None
        taken_over = None

        def _request(self, header: dict, payload: bytes = b"", *, deadline_s: float | None = None):
            calls.append((header, deadline_s))
            op = header["op"]
            if op == "lcr_identity":
                return {"ok": True, "identity": "FNIRSI,LC1020E,0,OpenLCR v1.0.0"}, b""
            if op == "lcr_query":
                if header.get("cmd") == "LOG?":
                    return {"ok": True, "lines": []}, b""
                if header.get("cmd") == "*OPC?":
                    return {"ok": True, "reply": "1"}, b""
                return {
                    "ok": True,
                    "reply": "10.0,1000,stable,R,1.00000e+01,Ohm,ESR,1.00000e+01,Ohm,1.00000e+01,0.0",
                }, b""
            if op == "lcr_write":
                return {"ok": True}, b""
            if op == "lcr_screen":
                return {"ok": True}, b"BM" + b"\x01" * 10
            raise AssertionError(f"unexpected op {op}")

        def close(self) -> None:
            pass

    link = RemoteOpenLcrLink(_FakeTransport(), model="openlcr")
    with OpenLCR(link) as lcr:
        assert lcr.identity.model == "LC1020E"
        assert lcr.opc() is True
        reading = lcr.measure()
        assert reading.value == pytest.approx(10.0)
        lcr.clear_errors()
        assert lcr.screenshot_bmp() == b"BM" + b"\x01" * 10
        assert lcr.export_log() == []

    assert [c[0]["op"] for c in calls] == [
        "lcr_identity",
        "lcr_query",
        "lcr_query",
        "lcr_write",
        "lcr_screen",
        "lcr_query",
    ]


def test_zero_pyside6_imports_in_openlcr_package() -> None:
    pkg_dir = Path(__file__).resolve().parents[2] / "src" / "metrideck" / "instruments" / "openlcr"
    py_files = sorted(pkg_dir.glob("*.py"))
    assert len(py_files) >= 6
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        assert "PySide6" not in text, f"Unexpected PySide6 reference in {path.name}"

    orig_import = builtins.__import__

    def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("PySide6"):
            raise AssertionError("PySide6 must not be imported by metrideck.instruments.openlcr")
        return orig_import(name, globals, locals, fromlist, level)

    old_import = builtins.__import__
    builtins.__import__ = _guarded_import
    try:
        # Re-verify package functions execute without PySide6
        with OpenLCR.open(fake=True) as lcr:
            assert lcr.measure().is_stable
    finally:
        builtins.__import__ = old_import


class _LatePort:
    """A serial port whose answer to the first `MEAS?` comes after the read timeout: it lands ahead of the next
    command's own answer, as a slow meter's late reply does. Each `MEAS?` row carries its command's number."""

    def __init__(self) -> None:
        self.timeout = 3.0
        self.in_waiting = 0
        self.rx: list[bytes] = []
        self.late: bytes | None = None
        self.n = 0
        self.sent: list[str] = []

    def write(self, data: bytes) -> None:
        cmd = data.decode().strip()
        self.sent.append(cmd)
        self.n += 1
        if self.late is not None:
            self.rx.append(self.late)
            self.late = None
        name = cmd.split()[0]
        reply = {
            "MEAS?": f"{self.n}.000,1000,stable,C,1.00000e-06,F,ESR,4.5e-01,Ohm,1.59e+03,-89.9\n",
            "*IDN?": "FNIRSI,LC1020E,0,OpenLCR v1.0.0\n",
            "SYST:ERR?": "0,No error\n",
        }.get(name, "")
        if name == "MEAS?" and self.n == 1:
            self.late = reply.encode()
            return
        if reply:
            self.rx.append(reply.encode())

    def flush(self) -> None:
        pass

    def read_until(self, _term: bytes) -> bytes:
        return self.rx.pop(0) if self.rx else b""


def test_a_late_reply_does_not_shift_every_later_answer() -> None:
    """Review finding 4: one `MEAS?` answered after the timeout used to be read as the next command's answer,
    and every reading after it one behind. The link now puts itself back in step (`*IDN?`) first."""
    from metrideck.instruments.openlcr.driver import SerialOpenLcrLink
    from metrideck.instruments.openlcr.protocol import parse_idn

    link = SerialOpenLcrLink("COMX")
    port = _LatePort()
    link._serial = port
    link._identity = parse_idn("FNIRSI,LC1020E,0,OpenLCR v1.0.0")
    lcr = OpenLCR(link)
    with pytest.raises(ScopeTimeout):
        lcr.measure()
    second = lcr.measure()                      # its own row (command 3), not command 1's late one
    assert port.sent[1:] == ["*IDN?", "MEAS?"]
    assert second.t_s == 3.0
    third = lcr.measure()                       # in step: no more *IDN?
    assert third.t_s == 4.0 and port.sent[-1] == "MEAS?" and port.sent.count("*IDN?") == 1


def test_a_link_that_cannot_be_put_back_in_step_refuses_and_tries_again() -> None:
    from metrideck.instruments.openlcr.driver import SerialOpenLcrLink
    from metrideck.instruments.openlcr.protocol import parse_idn

    link = SerialOpenLcrLink("COMX")
    port = _LatePort()
    link._serial = port
    link._identity = parse_idn("FNIRSI,LC1020E,0,OpenLCR v1.0.0")
    lcr = OpenLCR(link)
    with pytest.raises(ScopeTimeout):
        lcr.measure()
    port.late = None                            # the meter went quiet: *IDN? is not answered either
    real_write = port.write
    port.write = lambda data: port.sent.append(data.decode().strip())
    with pytest.raises(ScopeTimeout, match="out of step"):
        lcr.measure()
    assert port.sent[-1] == "*IDN?"             # the MEAS? was never sent out of step
    port.write = real_write                     # it answers again: the next exchange gets back in step
    assert lcr.measure().t_s == float(port.n)


def test_a_failed_run_keeps_its_own_error_and_the_restore_puts_bias_back_last() -> None:
    """Review finding 8: the restore after a run puts bias back last, even when the meter writes its BIAS:FROM
    threshold in a form `set_bias` does not take, and a run that failed raises its own error, not the restore's."""
    link = FakeLCRLink(ResistorDut(100.0))
    with OpenLCR(link) as lcr:
        lcr.set_level(0.3)
        lcr.set_freq("1K")
        lcr.set_bias(True, bias_from="1e-4")
        link.bias_from = "0.0001"                       # a real meter may answer BIAS:FROM? like this
        with pytest.raises(RuntimeError, match="the run broke"):
            with lcr.preserved():
                lcr.set_bias(False)
                lcr.set_freq("100K")
                raise RuntimeError("the run broke")
        restored = lcr.config()
        assert restored.bias is True and restored.freq_hz == 1000 and restored.bias_from == "1e-4"

        # a restore that fails as well is named on the run's error, which is still the one raised
        real_set_func = lcr.set_func

        def refuse_func(func):
            raise OpenLcrError(-222, "data out of range")

        with pytest.raises(RuntimeError) as err:
            with lcr.preserved():
                lcr.set_func("Z")
                lcr.set_func = refuse_func
                raise RuntimeError("the run broke again")
        assert "function" in err.value.restore_failed and "data out of range" in err.value.restore_failed
        assert lcr.config().bias is True                # the other steps, bias included, still ran
        lcr.set_func = real_set_func
