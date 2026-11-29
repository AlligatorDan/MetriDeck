import pytest

from hantek_dso2000 import Scope
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.features import FEATURES, Setting
from hantek_dso2000.scope import SNAPSHOT_KEYS, _same_reply


def _legal_values(row: Setting) -> list[str]:
    if row.kind == "enum":
        return list(row.tokens.values())
    if row.kind == "bool01":
        return ["1", "0"]
    if row.kind == "boolonoff":
        return ["ON", "OFF"]
    if row.kind == "text":
        return ["L,H", "H,H"]
    if row.legal:
        return [str(int(v)) for v in row.legal]
    lo, hi = row.lo, row.hi
    if row.kind == "int":
        return [str(int(hi)), str(int(lo))]
    return [f"{hi:.6e}", f"{lo:.6e}"]


def _other_legal(row: Setting, current: str) -> str:
    return next(v for v in _legal_values(row) if not _same_reply(v, current))


@pytest.mark.parametrize("key", list(FEATURES))
def test_fake_reads_back_a_legal_write(key):
    t = FakeTransport()
    row = FEATURES[key]
    v = _other_legal(row, row.default)
    t.write(row.write_cmd(v))
    assert _same_reply(t.query(row.query_cmd), v)


@pytest.mark.parametrize("key", list(FEATURES))
def test_fake_starts_at_the_real_units_defaults(key):
    row = FEATURES[key]
    assert _same_reply(FakeTransport().query(row.query_cmd), row.default)


def test_fake_ignores_illegal_enum_and_clamps_where_hardware_clamps():
    t = FakeTransport()
    t.write(":TRIGger:MODE WINdow")
    assert t.query(":TRIGger:MODE?") == "EDGE"
    t.write(":TRIGger:UART:WIDTh 9")
    assert t.query(":TRIGger:UART:WIDTh?") == "8"
    t.write(":ACQuire:COUNt 5")
    assert t.query(":ACQuire:COUNt?") == "8"
    t.write(":DDS:BURSt:CNT 10000")
    assert t.query(":DDS:BURSt:CNT?") == "1024"


def test_fake_indexed_data_needs_the_comma_form_and_times_out_past_the_last_index():
    t = FakeTransport()
    t.write(":TRIGger:CAN:DATA 2 18")              # the manual's form: ignored by the unit
    assert t.query(":TRIGger:CAN:DATA? 2") == "255"
    t.write(":TRIGger:CAN:DATA 2,18")
    assert t.query(":TRIGger:CAN:DATA? 2") == "18"
    assert t.query(":TRIGger:CAN:DATA? 1") == "255"
    from hantek_dso2000.errors import ScopeTimeout
    with pytest.raises(ScopeTimeout):
        t.query(":TRIGger:IIC:DATA? 8")


def test_snapshot_covers_every_table_key_in_a_safe_order():
    keys = list(SNAPSHOT_KEYS)
    for k in FEATURES:
        assert k in keys
    assert keys[-1] == ":RUNning"
    assert keys.index(":TRIGger:EDGe:LEVel") < keys.index(":TRIGger:MODE")
    assert keys.index(":DDS:BURSt:SWITch") < keys.index(":DDS:SWITch")


def test_settings_reads_indexed_keys():
    snap = Scope.open(fake=True).settings()
    assert snap[":TRIGger:IIC:DATA#7"] == "255"


def test_preserved_restores_every_table_key():
    s = Scope.open(fake=True)
    before = s.settings()
    with s.preserved():
        for key, row in FEATURES.items():
            current = before.get(key, before.get(f"{key}@AM"))     # depth/deviation is keyed per type
            s.raw(row.write_cmd(_other_legal(row, current)))
        assert s.settings() != before
    assert s.settings() == before


def test_indexed_data_restored_per_index():
    s = Scope.open(fake=True)
    with s.preserved():
        s.raw(":TRIGger:CAN:DATA 2,18")
        assert s.raw(":TRIGger:CAN:DATA? 2") == "18"
    assert s.raw(":TRIGger:CAN:DATA? 2") == "255"


def test_force_keeps_the_scope_running():
    s = Scope.open(fake=True)
    with s.preserved():
        s.raw(":TRIGger:FORCe")
        assert s.running
    assert s.running


def test_apply_with_indexed_key_reads_back():
    s = Scope.open(fake=True)
    assert s._apply(":TRIGger:LIN:DATA", 18, int, "LIN data 1", key=":TRIGger:LIN:DATA#1") == 18
    assert s.raw(":TRIGger:LIN:DATA? 1") == "18"


def test_fake_logs_commands():
    t = FakeTransport()
    t.write(":TRIGger:MODE PULSe")
    assert t.log[-1] == ":TRIGger:MODE PULSe"


@pytest.mark.parametrize("cmd,query", [(":TRIG:PULS:WID 1e-3", ":TRIGger:PULSe:WIDth?"),
                                       (":ACQ:COUN 16", ":ACQuire:COUNt?"),
                                       (":CHAN1:BWL ON", ":CHANnel1:BWLimit?"),
                                       (":DDS:BURS:SWIT ON", ":DDS:BURSt:SWITch?")])
def test_short_form_writes_are_understood_and_restored(cmd, query):
    s = Scope.open(fake=True)
    before = s.raw(query)
    with s.preserved():
        s.raw(cmd)
        assert s.raw(query) != before                 # the fake understands the short form
    assert s.raw(query) == before                     # and preserved() restores it
