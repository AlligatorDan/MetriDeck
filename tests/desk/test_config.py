import json

from metrideck.config import DeskConfig, DeviceMath

MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}


def test_device_math_persists(tmp_path):
    p = tmp_path / "cfg" / "metrideck.json"
    DeviceMath(DeskConfig.load(p)).set("fluke1", [MUL])
    again = DeviceMath(DeskConfig.load(p))
    assert again.get("fluke1") == [MUL]
    assert again.get("hantek") == []


def test_device_math_ignores_non_list_values(tmp_path):
    p = tmp_path / "metrideck.json"
    p.write_text(json.dumps({"math": {"fluke1": 5, "ok": [MUL]}}), encoding="utf-8")
    dm = DeviceMath(DeskConfig.load(p))
    assert dm.get("fluke1") == []
    assert dm.get("ok") == [MUL]


def test_device_math_get_returns_a_copy(tmp_path):
    dm = DeviceMath(DeskConfig.load(tmp_path / "metrideck.json"))
    dm.set("hantek", [MUL])
    dm.get("hantek").clear()
    assert dm.get("hantek") == [MUL]


def test_device_math_save_failure_is_swallowed(tmp_path):
    def boom():
        raise OSError("disk full")

    dm = DeviceMath(DeskConfig.load(tmp_path / "metrideck.json"), save=boom)
    dm.set("hantek", [MUL])
    assert dm.get("hantek") == [MUL]


def test_default_config_path_uses_env_or_platformdirs(tmp_path, monkeypatch):
    from metrideck import config

    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(tmp_path / "custom.json"))
    assert config.default_config_path() == tmp_path / "custom.json"
    monkeypatch.delenv("METRIDECK_DESK_CONFIG")
    calls = []
    monkeypatch.setattr(config.platformdirs, "user_config_path",
                        lambda *a, **kw: calls.append((a, kw)) or (tmp_path / "cfg" / "MetriDeck"))
    assert config.default_config_path() == tmp_path / "cfg" / "MetriDeck" / "metrideck.json"
    assert calls == [(("MetriDeck",), {"appauthor": False, "roaming": True})]


def test_the_folders_are_kept(tmp_path):
    config = DeskConfig.load(tmp_path / "metrideck.json")
    assert config.runs_dir.name == "runs" and config.runs_dir.parent == config.captures_dir.parent
    for name in ("captures_dir", "reports_dir", "logs_dir", "runs_dir"):
        setattr(config, name, tmp_path / name)
    config.save()
    again = DeskConfig.load(tmp_path / "metrideck.json")
    assert [getattr(again, n) for n in ("captures_dir", "reports_dir", "logs_dir", "runs_dir")] == [
        tmp_path / n for n in ("captures_dir", "reports_dir", "logs_dir", "runs_dir")]
