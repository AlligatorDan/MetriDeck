import json

import pytest
from click.testing import CliRunner

from hantek_dso2000.cli import main


def run(*args):
    return CliRunner().invoke(main, ["--fake", *args])


@pytest.mark.parametrize("argv,expect", [
    (["trigger", "pulse", "source=ch1", "when=greater", "width=400u", "level=2.5"], "mode=pulse"),
    (["trigger", "pulse", "width=400u"], "width=400"),
    (["trigger", "uart", "baud=115k", "data=0x55"], "data=85"),
    (["trigger", "can", "id=0x123", "data=0x12,0x34"], "data=[18, 52]"),
    (["trigger", "i2c", "scl=ch1", "sda=ch2", "address=0x50"], "mode=i2c"),
    (["trigger", "slope", "when=less", "time=20u", "high=4", "low=1"], "mode=slope"),
    (["trigger", "pattern", "ch1=high", "ch2=any"], "ch2=any"),
    (["trigger", "video", "standard=pal", "line=600"], "line=600"),
    (["trigger", "edge", "source=ch2", "level=0.5"], "mode=edge"),
    (["trigger", "force"], "forced"),
    (["acquire", "type=average", "count=16"], "count=16"),
    (["mod", "am", "freq=200", "depth=100"], "kind=am"),
    (["mod", "fm", "freq=1k", "deviation=500", "wave=square"], "wave=square"),
    (["mod", "off"], "modulation off"),
    (["burst", "3"], "cycles=3"),
    (["burst", "infinite"], "infinite=on"),
    (["burst", "fire"], "fired"),
    (["burst", "off"], "burst off"),
    (["set", "ch1", "bwlimit=on", "invert=off"], "bwlimit=on"),
    (["set", "trigger", "holdoff=10u"], "holdoff=10"),
    (["get", "acquire"], "type=normal"),
    (["get", "trigger"], "mode=edge"),
])
def test_cli_feature_commands(argv, expect):
    r = run(*argv)
    assert r.exit_code == 0, r.output
    assert expect in r.output


@pytest.mark.parametrize("argv", [
    ["trigger", "window"],
    ["trigger", "uart", "width=7", "data=200"],
    ["trigger", "uart", "data=1.5"],
    ["trigger", "pulse", "colour=red"],
    ["trigger", "pulse", "width"],
    ["trigger", "force", "level=1"],
    ["acquire", "type=hresolution"],
    ["acquire", "colour=red"],
    ["mod", "am", "freq=200", "deviation=5"],
    ["mod", "am"],
    ["burst", "zero"],
    ["burst", "0"],
])
def test_cli_feature_errors_exit_2(argv):
    r = run(*argv)
    assert r.exit_code == 2, r.output


def test_cli_json_trigger():
    r = run("--json", "trigger", "uart", "data=0x55")
    assert r.exit_code == 0, r.output
    d = json.loads(r.stdout)
    assert d["mode"] == "uart" and d["data"] == 0x55


def test_cli_json_get_gen_has_modulation_and_burst():
    r = run("--json", "get", "gen")
    d = json.loads(r.stdout)
    assert "modulation" in d and "burst" in d
