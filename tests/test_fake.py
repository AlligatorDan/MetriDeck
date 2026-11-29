import pytest

from hantek_dso2000.errors import ScopeTimeout
from hantek_dso2000.fake import FakeTransport


def test_identity():
    t = FakeTransport()
    assert t.query("*IDN?") == "undefined, DSO2D15, FAKE0001, 3.0.0(230831.00)"


def test_set_then_query_long_and_short():
    t = FakeTransport()
    t.write(":CHANnel1:SCALe 2")
    assert t.query(":CHAN1:SCAL?") == "2.000e+00"
    t.write(":CHAN2:DISP ON")
    assert t.query(":CHANNEL2:DISPLAY?") == "1"


def test_defaults_match_bench():
    t = FakeTransport()
    assert t.query(":CHANnel1:DISPlay?") == "1"
    assert t.query(":CHANnel1:SCALe?") == "1.000e+01"
    assert t.query(":CHANnel2:OFFSet?") == "-10"
    assert t.query(":TIMebase:SCALe?") == "5.000000e-03"
    assert t.query(":TRIGger:SWEep?") == "AUTO"
    assert t.query(":DDS:SWITch?") == "OFF"
    assert t.query(":DDS:TYPE?") == "RAMP"
    assert t.query(":RUNning?") == "ON"


def test_hang_raises_timeout():
    with pytest.raises(ScopeTimeout):
        FakeTransport(hang=True).query("*IDN?")


def test_unknown_command_times_out_like_real():
    t = FakeTransport()
    with pytest.raises(ScopeTimeout):
        t.query(":ACQuire:MODE?")
    # and the transport still works afterwards
    assert t.query(":RUNning?") == "ON"


def test_illegal_values_are_ignored_like_real():
    t = FakeTransport()
    t.write(":TIMebase:SCALe 0.0003")       # not 1-2-5
    assert t.query(":TIMebase:SCALe?") == "5.000000e-03"
    t.write(":CHANnel1:PROBe 5")
    assert t.query(":CHANnel1:PROBe?") == "1.000e+00"
    t.write(":DDS:TYPE BOGUS")
    assert t.query(":DDS:TYPE?") == "RAMP"


def test_clamps_and_snaps_like_real():
    t = FakeTransport()
    t.write(":DDS:AMP 10")
    assert t.query(":DDS:AMP?") == "7.000000e+00"
    t.write(":DDS:FREQ 1e8")
    assert t.query(":DDS:FREQ?") == "2.500000e+07"
    t.write(":CHANnel2:SCALe 1")
    t.write(":CHANnel2:OFFSet 2.5")
    assert t.query(":CHANnel2:OFFSet?") == "2.48"
    t.write(":TRIGger:EDGe:SOURce CHANnel2")
    t.write(":TRIGger:EDGe:LEVel 0.123")
    assert t.query(":TRIGger:EDGe:LEVel?") == "1.200000e-01"


def test_drop_writes():
    t = FakeTransport()
    t.drop_writes = 1
    t.write(":CHANnel1:SCALe 2")
    assert t.query(":CHANnel1:SCALe?") == "1.000e+01"
    t.write(":CHANnel1:SCALe 2")
    assert t.query(":CHANnel1:SCALe?") == "2.000e+00"


def test_single_stops_and_auto_does_not_restart():
    t = FakeTransport()
    t.write(":TRIGger:SWEep SINGle")
    assert t.query(":RUNning?") == "OFF"
    t.write(":TRIGger:SWEep AUTO")
    assert t.query(":TRIGger:SWEep?") == "AUTO"
    assert t.query(":RUNning?") == "OFF"
    t.write(":RUNning ON")
    assert t.query(":RUNning?") == "ON"
