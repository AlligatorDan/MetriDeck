from hantek_dso2000.features import ACQ_TYPES, FEATURES, TRIGGER_MODES
from hantek_dso2000.scpi import canon


def test_canon_accepts_underscore_nodes():
    assert canon(":TRIGger:UNDER_Am:TIME") == "TRIG:UNDER_AM:TIME"


def test_indexed_setting_commands():
    s = FEATURES[":TRIGger:CAN:DATA#2"]
    assert s.key == ":TRIGger:CAN:DATA#2"
    assert s.query_cmd == ":TRIGger:CAN:DATA? 2"
    assert s.write_cmd("18") == ":TRIGger:CAN:DATA 2,18"     # the manual's "2 18" form is ignored


def test_plain_setting_commands():
    s = FEATURES[":TRIGger:PULSe:WIDth"]
    assert (s.key, s.query_cmd, s.write_cmd("3e-06")) == (
        ":TRIGger:PULSe:WIDth", ":TRIGger:PULSe:WIDth?", ":TRIGger:PULSe:WIDth 3e-06")


def test_every_enum_has_tokens_and_every_number_has_range_and_default():
    for s in FEATURES.values():
        assert s.default, s.key
        if s.kind == "enum":
            assert s.tokens, s.key
        if s.kind in ("float", "int"):
            assert s.lo is not None and s.hi is not None, s.key


def test_i2c_has_eight_data_indexes_can_and_lin_four():
    assert [k for k in FEATURES if k.startswith(":TRIGger:IIC:DATA#")] == [f":TRIGger:IIC:DATA#{i}" for i in range(8)]
    for bus in ("CAN", "LIN"):
        assert [k for k in FEATURES if k.startswith(f":TRIGger:{bus}:DATA#")] == \
            [f":TRIGger:{bus}:DATA#{i}" for i in range(4)]


def test_excluded_commands_are_absent():
    assert "WINdow" not in TRIGGER_MODES.values()
    assert "HRESolution" not in ACQ_TYPES.values()
    assert not any("PATTern:LEVel" in k or "WINDOw" in k for k in FEATURES)
    assert ":TRIGger:LIN:ALEVel" not in FEATURES          # firmware returns 0 / garbage


def test_restore_order_constraints():
    keys = list(FEATURES)
    assert keys.index(":DDS:MODE:DEPThordeviation") < keys.index(":DDS:MODE:TYPE")
    assert keys.index(":DDS:MODE:TYPE") < keys.index(":DDS:WAVE:MODE")
    assert keys.index(":DDS:BURSt:CNT") < keys.index(":DDS:BURSt:SWITch")
    subs = [k for k in keys if k.startswith(":TRIGger:") and k not in (":TRIGger:MODE", ":TRIGger:HOLDoff")]
    assert max(keys.index(k) for k in subs) < keys.index(":TRIGger:MODE")
    assert keys.index(":ACQuire:COUNt") < keys.index(":ACQuire:TYPE")
