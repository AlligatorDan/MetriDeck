"""A board that speaks text and has no `identify`: nobody can ask it where its late answers end. So an answer that may be the
late one to another question counts for nothing, and the question is asked again."""
from __future__ import annotations

import pytest
import yaml
from click.testing import CliRunner

from metrideck import cli_io
from metrideck.cli import main
from metrideck.errors import ExchangeFailed

from .rig import TEXT, Rig, described
from .test_textlink import make_link  # noqa: F401 - a fixture
from .test_typed_lines import WINDOW, typed

NO_NAME = {"outputs": None, "actions": None, "identify": None, "keepalive": None, "error": None, "inputs": {"t1": {}, "t2": {}}}
BARE = [{"send": "T1?", "reply": "{t1}"}, {"send": "T2?", "reply": "{t2}"}]
FRAMED = [{"send": "T1?", "reply": "T1={t1}"}, {"send": "T2?", "reply": "T2={t2}"}]


def two_sensors(reads=BARE, **changes) -> tuple[Rig, str]:
    rig = Rig(TEXT, **{**NO_NAME, "reads": reads, **changes})
    rig.board.set_input("t1", 11)
    rig.board.set_input("t2", 177)
    s = rig.session()
    assert (rig.io.read(s, "t1").value, rig.io.read(s, "t2").value) == (11, 177)
    return rig, s


def read(rig: Rig, s: str, name: str) -> object:
    try:
        return rig.io.read(s, name).value
    except ExchangeFailed:
        return None


@pytest.mark.parametrize("pause", [0.0, 0.3, 1.0])
@pytest.mark.parametrize("late_by", [0.1, 0.25, 0.4, 0.9, 1.3])
def test_a_late_answer_is_never_the_value_of_another_input(late_by, pause):
    rig, s = two_sensors()
    rig.board.late_by, rig.board.faults["T1?"] = late_by, "late_reply"
    pairs = []
    for _ in range(20):
        pairs.append((read(rig, s, "t1"), read(rig, s, "t2")))
        rig.pass_time(pause)
    assert {t1 for t1, _ in pairs} <= {11, None} and {t2 for _, t2 in pairs} <= {177, None}
    assert pairs.count((11, 177)) >= 18 and rig.io.view().contact == "open"


@pytest.mark.parametrize("fault", ["lost_command", "lost_reply", "garbled_reply", "late_reply"])
def test_each_question_is_asked_once_again_after_a_while(fault):
    """Its answer was lost for good, or has come: a board that says nothing for so long owes none."""
    rig, s = two_sensors()
    rig.board.faults["T1?"] = fault
    for _ in range(10):
        assert (read(rig, s, "t1"), read(rig, s, "t2")) == (11, 177)
        rig.pass_time(1)
    rig.board.received.clear()
    assert (read(rig, s, "t1"), read(rig, s, "t2")) == (11, 177)
    assert rig.board.received == ["T1?", "T2?"]


def test_answers_that_say_what_they_are_about_are_asked_for_once():
    rig, s = two_sensors(FRAMED)
    rig.board.late_by, rig.board.faults["T1?"] = 0.4, "late_reply"
    read(rig, s, "t1")
    rig.board.received.clear()
    for _ in range(5):
        assert (read(rig, s, "t1"), read(rig, s, "t2")) == (11, 177)
    assert len(rig.board.received) == 10


def test_the_late_answer_to_a_typed_line_is_no_value():
    rig, _ = two_sensors()
    window = rig.session(**WINDOW)
    rig.board.late_by, rig.board.faults["T1?"] = 0.4, "late_reply"
    assert typed(rig, window, "T1?") == []
    assert [read(rig, window, "t2") for _ in range(5)] == [177] * 5


def test_a_late_answer_that_comes_after_connecting_again(make_link):  # noqa: F811
    """A serial port that is opened again may still bring it: the new link knows what the one before has asked."""
    before, link = (make_link(**NO_NAME, reads=BARE) for _ in range(2))
    for each in (before, link):
        each.board.update({"T1?": [(0.01, b"11\n")], "T2?": [(0.01, b"177\n")]})
    before.open()
    before.board["T2?"] = []
    with pytest.raises(ExchangeFailed, match="no reply"):
        before.poll(1)
    link.time.now = before.time.now
    link.goes_on(before, after_a_rest=False)
    connect = link.scripted.connect

    def brings_it():
        stream = connect()
        stream.prints(0.405, b"177\n")            # (just after it has waited for quiet)
        return stream
    link._connect = brings_it
    link.open()
    values = []
    while len(values) < 3:
        heard = link.poll(1)
        values += [] if link.doubtful else [heard["t2"].value]
    assert values == [177, 177, 177]


def test_trying_a_file_reads_everything_although_the_board_has_just_started(tmp_path, monkeypatch):
    """`io try`: its first questions were lost while it started, so its first answer may be to one of them."""
    class Starts(cli_io.SimBoard):
        def __init__(self, *args, **kw) -> None:
            super().__init__(*args, **kw)
            self.restarts_on_connect = 1.7
            self._inputs.update(t1="11", t2="177")
    monkeypatch.setattr(cli_io, "SimBoard", Starts)
    file = tmp_path / "two.yaml"
    file.write_text(yaml.safe_dump(described(**NO_NAME, reads=BARE)), encoding="utf-8")
    result = CliRunner().invoke(main, ["io", "try", str(file), "--fake"])
    assert result.exit_code == 0 and "t1 = 11 " in result.output and "t2 = 177" in result.output
