"""A part never passes on a reading that is none, or on limits in another unit."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.errors import DsoError
from metrideck.instruments.openlcr import driver as lcr_driver
from metrideck.instruments.openlcr.driver import OpenLCR, SerialOpenLcrLink
from metrideck.instruments.openlcr.fake import CapacitorDut, FakeLCR, FakeLCRLink, ResistorDut
from metrideck.instruments.openlcr.protocol import OpenLcrError, parse_hist_rows, parse_idn, parse_match_rows, parse_meas_row
from metrideck.instruments.openlcr.workflows import BatchSpec, SweepPoint, main_quantity


def _measured(**changes):
    with FakeLCR(CapacitorDut(100e-6, esr_ohm=0.3)) as lcr:
        lcr.set_freq(1000)
        return replace(lcr.measure(), **changes)


@pytest.mark.parametrize("state", ["settling", "overload", "short", "hold", ""])
def test_a_reading_that_is_not_stable_does_not_pass(state):
    spec = BatchSpec(nominal=100e-6, unit="F", tol_pct=20)
    assert spec.evaluate(_measured())[0] == "PASS"
    verdict, why = spec.evaluate(_measured(state=state))
    assert verdict == "FAIL" and "not stable" in why and repr(state) in why


def _run(*args):
    result = CliRunner().invoke(cli.main, ["--json", "lcr", "--fake", *args])
    return result, (json.loads(result.output) if result.exit_code == 0 else None)


@pytest.mark.parametrize("nominal, unit", [("100", "uF"), ("0.1", "mF"), ("1e-4", "F"), ("100", "µF"), ("100000", "nF")])
def test_the_unit_of_a_batch_is_that_of_its_limits(nominal, unit):
    """The help said `uF`, and then every part failed: the meter answers in farads."""
    result, data = _run("batch", "--nominal", nominal, "--unit", unit, "--param", "C", "--tol-pct", "20", "--count", "1",
                        "--manual")
    assert result.exit_code == 0, result.output
    assert data["summary"]["pass"] == 1
    _result, data = _run("batch", "--nominal", "47", "--unit", "uF", "--tol-pct", "20", "--count", "1", "--manual")
    assert data is None or data["summary"]["pass"] == 0


def test_the_other_limits_are_in_that_unit_too():
    result, data = _run("batch", "--nominal", "100", "--unit", "uF", "--tol-low", "80", "--tol-high", "120", "--count", "1",
                        "--manual")
    assert result.exit_code == 0, result.output
    assert data["summary"]["pass"] == 1


@pytest.mark.parametrize("unit", ["V", "uX", "farts"])
def test_a_unit_that_the_meter_does_not_have(unit):
    result, _data = _run("batch", "--nominal", "100", "--unit", unit, "--tol-pct", "20", "--count", "1", "--manual")
    assert result.exit_code != 0 and "--unit" in result.output + str(result.stderr_bytes or "")


@pytest.fixture
def one_meter(monkeypatch):
    """Every `lcr` command gets this meter, as with a real one."""
    link = FakeLCRLink(CapacitorDut(100e-6, esr_ohm=0.3))
    link.close = lambda: None
    monkeypatch.setattr(lcr_driver, "FakeLCRLink", lambda *a, **k: link, raising=False)
    monkeypatch.setattr(OpenLCR, "open", classmethod(lambda cls, *a, **k: cls(link)))
    monkeypatch.setattr(OpenLCR, "connect", classmethod(lambda cls, *a, **k: cls(link)))
    return OpenLCR(link)


def test_where_the_bias_comes_from_does_not_switch_auto_off(one_meter):
    one_meter.set_bias("AUTO")
    result, data = _run("set", "--bias-from", "1e-6")
    assert result.exit_code == 0, result.output
    assert one_meter.config().bias_auto and data["bias_auto"]


def test_a_level_that_the_bias_has_lowered_is_a_warning(one_meter):
    """0.6 V was set and confirmed, and then the bias made it 0.3 V."""
    result, data = _run("set", "--level", "0.6", "--bias", "1")
    assert result.exit_code == 0, result.output
    assert data["level_v"] == pytest.approx(0.3)
    assert data["warnings"] == ["LEV: asked for 0.6 V, the meter has 0.3 V"]


# ---- the link --------------------------------------------------------------------------------------------------------
class _Port:
    timeout, in_waiting = 3.0, 0

    def __init__(self) -> None:
        self.sent, self.rx = [], []

    def write(self, data: bytes) -> None:
        cmd = data.decode().strip()
        self.sent.append(cmd)
        self.rx.append({"MEAS?": b"ERR -200,busy\n", "*IDN?": b"FNIRSI,LC1020E,0,OpenLCR v1.0.0\n"}.get(cmd, b"0,No error\n"))

    def flush(self) -> None: ...

    def read_until(self, _end: bytes) -> bytes:
        return self.rx.pop(0) if self.rx else b""


def test_a_refusal_is_an_answer_and_the_link_stays_in_step():
    link = SerialOpenLcrLink("COMX")
    link._serial, link._identity = _Port(), parse_idn("FNIRSI,LC1020E,0,OpenLCR v1.0.0")
    meter = OpenLCR(link)
    for _ in range(2):
        with pytest.raises(OpenLcrError, match="busy"):
            meter.measure()
    assert link._serial.sent == ["MEAS?", "MEAS?"] and not link._out_of_step


@pytest.mark.parametrize("parse", [parse_match_rows, parse_hist_rows])
def test_an_error_in_a_list_is_the_meters_error(parse):
    with pytest.raises(OpenLcrError, match="busy"):
        parse(["ERR -200,busy"])
    with pytest.raises(DsoError):
        parse(["1,2"])


# ---- a sweep that goes from C to L ---------------------------------------------------------------------------------------
def test_the_main_quantity_of_a_sweep():
    def point(param, value, unit):
        return SweepPoint(1000, "stable", param, value, unit, "ESR", 0.1, "Ohm", 1.0, 0.0)
    points = [point("L", 1e-9, "H"), point("C", 1e-6, "F"), point("C", 2e-6, "F"), point("R", None, "Ohm"), point("R", None, "Ohm")]
    assert main_quantity(points) == ("C", "F") and main_quantity(points, secondary=True) == ("ESR", "Ohm")
    assert main_quantity([]) == ("", "")


# ---- as OpenLCR v1.1.2 does it (seen on the meter on 2026-12-28) --------------------------------------------------
class _Streaming:
    """A port on which rows of "Stream readings" come in as well."""

    ROW = b"53.153,120,stable,C,9.28419e-04,F,X,-1.42855e+00,Ohm,1.43656e+00,-8.39458e+01\r\n"

    def __init__(self) -> None:
        self.rx, self.later, self.timeout = b"", b"", 1.0

    @property
    def in_waiting(self) -> int:
        return len(self.rx)

    def write(self, data: bytes) -> None:
        self.rx += {b"FREQ?\n": b"120\r\n", b"LEV?\n": b"0.3\r\n"}[data]

    def read(self, count: int) -> bytes:
        got, self.rx = self.rx[:count], self.rx[count:] + self.later
        self.later = b""
        return got

    def read_until(self, end: bytes) -> bytes:
        line, found, self.rx = self.rx.partition(end)
        return line + found


@pytest.mark.parametrize("cut", [0, 40], ids=["whole rows", "a row that is just coming in"])
def test_rows_nobody_asked_for_are_no_answers(cut):
    link, port = SerialOpenLcrLink("COM7"), _Streaming()
    link._serial = port
    for _ in range(2):
        port.rx = port.ROW * 2 + port.ROW[:cut]
        port.later = port.ROW[cut:] if cut else b""
        assert [link.query("FREQ?"), link.query("LEV?")] == ["120", "0.3"]


def test_an_esr_too_small_to_measure_is_no_value():
    row = parse_meas_row("10.0,100000,stable,C,1.0e-06,F,ESR,--,Ohm,1.59155e+00,-8.99e+01")
    assert row.sec_value is None and row.value == 1e-6 and row.is_stable


def test_auto_bias_is_for_large_capacitors_only():
    with FakeLCR(CapacitorDut(100e-6, esr_ohm=0.3)) as lcr:
        lcr.set_bias(False)
        lcr.set_level(0.6)
        lcr.set_bias("AUTO")
        assert not lcr.config().bias                    # until it has seen what is connected
        lcr.measure()
        assert lcr.config().bias and lcr.config().level_v == 0.3
        lcr.link.set_dut(ResistorDut(9900.0))
        lcr.measure()
        assert not lcr.config().bias and lcr.config().bias_auto
