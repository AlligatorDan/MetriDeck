import json

from freescope.desk.config import DeskConfig, DeviceMath

MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}


def test_device_math_persists(tmp_path):
    p = tmp_path / "cfg" / "freescope.json"
    DeviceMath(DeskConfig.load(p)).set("fluke1", [MUL])
    again = DeviceMath(DeskConfig.load(p))
    assert again.get("fluke1") == [MUL]
    assert again.get("hantek") == []


def test_device_math_ignores_non_list_values(tmp_path):
    p = tmp_path / "freescope.json"
    p.write_text(json.dumps({"math": {"fluke1": 5, "ok": [MUL]}}), encoding="utf-8")
    dm = DeviceMath(DeskConfig.load(p))
    assert dm.get("fluke1") == []
    assert dm.get("ok") == [MUL]


def test_device_math_get_returns_a_copy(tmp_path):
    dm = DeviceMath(DeskConfig.load(tmp_path / "freescope.json"))
    dm.set("hantek", [MUL])
    dm.get("hantek").clear()
    assert dm.get("hantek") == [MUL]


def test_device_math_save_failure_is_swallowed(tmp_path):
    def boom():
        raise OSError("disk full")

    dm = DeviceMath(DeskConfig.load(tmp_path / "freescope.json"), save=boom)
    dm.set("hantek", [MUL])
    assert dm.get("hantek") == [MUL]
