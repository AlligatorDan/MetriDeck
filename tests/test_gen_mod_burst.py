import pytest

from hantek_dso2000 import Scope


@pytest.fixture
def s():
    return Scope.open(fake=True)


def test_am_returns_what_the_scope_kept_and_turns_on(s):
    assert s.gen.modulate("am", 200, depth=100) == {"kind": "am", "freq": 200.0, "depth": 100.0, "wave": "sine",
                                                    "on": True}


def test_fm_with_square_modulating_wave(s):
    out = s.gen.modulate("fm", 100, deviation=500, wave="square")
    assert out == {"kind": "fm", "freq": 100.0, "deviation": 500.0, "wave": "square", "on": True}


@pytest.mark.parametrize("args,kw", [
    (("am", 200), {"deviation": 5}), (("fm", 200), {"depth": 50}), (("am", 200), {"depth": 121}),
    (("pm", 200), {}), (("am", 0.5), {"depth": 50}), (("am", 60e3), {}), (("am", 200), {"wave": "noise"}),
    (("fm", 200), {"deviation": 0}),
])
def test_modulate_rejects_before_sending(s, args, kw):
    before = len(s.transport.log)
    with pytest.raises(ValueError):
        s.gen.modulate(*args, **kw)
    assert len(s.transport.log) == before


def test_am_depth_and_fm_deviation_are_separate_on_the_unit(s):
    s.gen.modulate("am", 200, depth=40)
    s.gen.modulate("fm", 100, deviation=700)
    s.gen.modulate("am", 200)
    assert s.gen.get()["modulation"]["depth"] == 40


def test_switching_am_to_fm_inside_preserved_restores_type_and_depth(s):
    s.gen.modulate("am", 200, depth=40)
    s.gen.modulate_off()
    with s.preserved():
        s.gen.modulate("fm", 100, deviation=500)
    assert s.gen.get()["modulation"] == {"on": False, "kind": "am", "freq": 200.0, "depth": 40.0, "wave": "sine"}


def test_modulate_off(s):
    s.gen.modulate("am", 200, depth=50)
    s.gen.modulate_off()
    assert s.gen.get()["modulation"]["on"] is False


def test_burst_cycles_and_infinite(s):
    assert s.gen.burst(3) == {"on": True, "cycles": 3}
    assert s.gen.burst(None) == {"on": True, "infinite": True}
    assert s.gen.get()["burst"] == {"on": True, "infinite": True}
    s.gen.burst_off()
    assert s.gen.get()["burst"]["on"] is False


@pytest.mark.parametrize("n", [0, 1025, 2.5, True])
def test_burst_rejects(s, n):
    with pytest.raises(ValueError):
        s.gen.burst(n)


def test_fire_burst_sends_the_trigger(s):
    s.gen.burst(3)
    s.gen.fire_burst()
    assert s.transport.log[-1] == ":DDS:BURSt:TRIGger"


def test_burst_restored(s):
    with s.preserved():
        s.gen.burst(10)
    assert s.gen.get()["burst"] == {"on": False, "cycles": 3}


@pytest.mark.parametrize("first,second", [(("am", {"depth": 60}), ("fm", {"deviation": 900})),
                                          (("fm", {"deviation": 900}), ("am", {"depth": 60}))])
def test_changing_both_am_and_fm_in_one_block_restores_both(s, first, second):
    s.gen.modulate("fm", 100, deviation=300)
    s.gen.modulate("am", 200, depth=40)
    with s.preserved():
        s.gen.modulate(first[0], 100, **first[1])
        s.gen.modulate(second[0], 100, **second[1])
    assert s.gen.get()["modulation"]["depth"] == 40
    s.gen.modulate("fm", 100)
    assert s.gen.get()["modulation"]["deviation"] == 300


def test_carrier_restored_before_modulation():
    from hantek_dso2000.scope import SNAPSHOT_KEYS
    keys = list(SNAPSHOT_KEYS)
    assert keys.index(":DDS:FREQ") < keys.index(":DDS:MODE:DEPThordeviation")
    assert keys.index(":DDS:BURSt:SWITch") < keys.index(":DDS:SWITch")
