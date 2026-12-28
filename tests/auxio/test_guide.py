"""What the guide for I/O boards shows works as it stands there."""
from __future__ import annotations

import re
import shlex
from pathlib import Path

import click
import pytest
import yaml

from metrideck.auxio.profile import load_io_profile, parse_io_profile
from metrideck.cli import main
from metrideck.service.bench import BenchStop

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs/guides/bench-io.md"
BOARDS = ROOT / "tools/io_boards"


def blocks(language: str) -> list[str]:
    found = re.findall(rf"^```{language}\n(.*?)^```", GUIDE.read_text("utf-8"), re.S | re.M)
    assert found, f"no {language} in the guide"
    return found


def whole_files() -> list[str]:
    return [text for text in blocks("yaml") if "archetype: io" in text]


def test_each_description_file_in_the_guide_can_be_read():
    assert whole_files()
    for text in whole_files():
        parse_io_profile(yaml.safe_load(text), source="guide")


def test_each_part_of_a_file_in_the_guide_can_be_read():
    """The short pieces, put into the whole file before them: what the guide says about a key is accepted by the parser."""
    whole, pieces = {}, 0
    for text in blocks("yaml"):
        piece = yaml.safe_load(text)
        if "archetype: io" in text:
            whole = piece
        else:
            pieces += 1
            parse_io_profile({**whole, **piece}, source="guide")
    assert pieces and whole["connection"] == "modbus-rtu"


def test_the_python_of_the_guide_runs(board_files, capsys, monkeypatch):
    (board_files / "bench-fixture.yaml").write_text(whole_files()[0], "utf-8")
    asked = []                                                  # (never the real service of this PC)
    monkeypatch.setattr("metrideck.ask_the_service", lambda name: asked.append(name) or BenchStop())
    monkeypatch.setattr("sys.argv", ["/bench/ripple_test.py"])
    scripts = [s for s in blocks("python") if "def test_" not in s]
    assert scripts
    for script in scripts:
        assert ('open_instrument("fixture")' in script) != ("metrideck.bench_safe_state()" in script)
        exec(compile(script.replace('open_instrument("fixture")', 'open_instrument("bench-fixture", fake=True)'),  # noqa: S102
                     str(GUIDE), "exec"), {})
    assert "degC" in capsys.readouterr().out and asked == ["ripple_test.py"]


def test_the_pytest_example_of_the_guide_passes(pytester, board_files):
    (board_files / "bench-fixture.yaml").write_text(whole_files()[0], "utf-8")
    tests = [s for s in blocks("python") if "def test_" in s]
    assert tests
    for text in tests:
        pytester.makepyfile(text.replace('instrument("fixture")', 'instrument("bench-fixture")'))
        result = pytester.runpytest("-p", "no:pytest-qt", "--metrideck-fake")
        assert result.ret == 0 and result.parseoutcomes()["passed"] >= 1


def test_the_commands_of_the_guide_exist(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("bench-fixture", "relay-module"):
        (tmp_path / f"{name}.yaml").touch()                     # what `io try` is given
    lines = [line.split("#")[0].strip() for text in blocks("bash") for line in text.splitlines()]
    lines = [line for line in lines if line.startswith("metrideck ")]
    assert any(line.startswith("metrideck io check") for line in lines)
    for line in lines:
        words, command = shlex.split(line)[1:], main
        while isinstance(command, click.Group) and words:
            assert words[0] in command.commands or words[0].startswith("-"), line
            command = command.commands.get(words.pop(0), command)
        if words:
            command.make_context(line, words, resilient_parsing=False)      # takes these arguments and options


@pytest.mark.parametrize("name, connection", [("mega-text", "serial"), ("nucleo-text", "serial"), ("pi-text", "tcp")])
def test_the_files_of_the_boards_for_the_check(name, connection):
    """The same board three times: only what tells them apart is different, so that swapped ports are noticed."""
    board = load_io_profile(BOARDS / f"{name}.yaml")
    assert (board.id, board.connection, board.identify.reply.template) == (name, connection, name)
    first = yaml.safe_load((BOARDS / "mega-text.yaml").read_text("utf-8"))
    differs = ("id", "display_name", "connection", "baudrate", "default_port", "identify")
    assert ({k: v for k, v in board.data.items() if k not in differs}
            == {k: v for k, v in first.items() if k not in differs})


def test_the_files_of_the_modules_for_the_check():
    mega, pi = (load_io_profile(BOARDS / f"{name}.yaml") for name in ("mega-modbus", "pi-modbus"))
    assert (mega.connection, pi.connection) == ("modbus-rtu", "modbus-tcp") and mega.identify.at == pi.identify.at
    assert mega.identify.value != pi.identify.value and mega.keepalive == pi.keepalive == "any"
    assert (mega.outputs, mega.inputs, mega.settings.timeout_s) == (pi.outputs, pi.inputs, pi.settings.timeout_s)


def test_the_links_of_the_guide_lead_somewhere():
    for target in re.findall(r"\]\((?!https?:)([^)#]+)", GUIDE.read_text("utf-8")):
        assert (GUIDE.parent / target).exists(), target
