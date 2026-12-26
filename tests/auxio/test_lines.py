"""A board that speaks text does not say what it answers. So a file in which two of its lines look alike is refused."""
from __future__ import annotations

import pytest

from .rig import profile

READS = [{"send": "K1?", "reply": "K1={dut_power}"}, {"send": "FAN?", "reply": "FAN={fan}"},
         {"send": "T?", "reply": "T={t_board}"}, {"send": "LID?", "reply": "LID={lid}"}]


def reads(**instead) -> list:
    """The four of them, some said by the board itself, or in other words."""
    return [{"reply": instead[each["send"][:-1]]} if each["send"][:-1] in instead else each for each in READS]


@pytest.mark.parametrize("changes, words", [
    ({"reads": reads(K1="{dut_power}", FAN="{fan}")}, "reads, entry 1.*reads, entry 2"),
    ({"reads": reads(T="{t_board}")}, "reads, entry 1.*reads, entry 3"),                # any word looks like that
    ({"reads": [*reads(LID="S={lid}")[1:], {"send": "K1?", "reply": "S={dut_power}"}]}, "reads, entry 3.*reads, entry 4"),
    ({"reads": [{"json": True, "channels": ["dut_power"]}, {"json": True, "channels": ["dut_power", "fan"]}, *READS[2:]]},
     "reads, entry 2.*reads, entry 1"),
    ({"reads": reads(LID="ERR {lid}")}, "reads, entry 4.*error"),
    ({"reads": reads(LID="OK {lid}"), "safe": {"send": "SAFE", "reply": "OK {what}"}}, "reads, entry 4.*safe"),
    ({"reads": reads(), "error": "{message}"}, "error"),
    ({"reads": [{"send": "T?", "reply": "{t_board}"}, *READS[:2], READS[3]], "error": "?"}, "error.*reads, entry 1"),
    ({"reads": reads(), "identify": {"send": "ID?", "regex": ".", "example": "me"}}, "identify"),
])
def test_two_lines_that_look_alike(changes, words):
    with pytest.raises(ValueError, match=words):
        profile(**changes)


@pytest.mark.parametrize("changes", [
    {},
    {"reads": reads(K1="K1={dut_power}", T="T={t_board}")},
    {"reads": [{"send": "K1?", "reply": "{dut_power}"}, {"send": "FAN?", "reply": "{fan}"}, {"send": "T?", "reply": "{t_board}"},
               {"send": "LID?", "reply": "{lid}"}]},                                    # it says one after the other
    {"reads": [{"json": True, "channels": ["dut_power", "fan"]}, {"json": True, "channels": ["t_board", "lid"]}]},
    {"reads": [{"json": True}]},
])
def test_lines_that_can_be_told_apart(changes):
    assert profile(**changes).reads
