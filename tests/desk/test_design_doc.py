"""The colours that docs/design-system.md names are the ones the desktop uses."""
import re
from pathlib import Path

import pytest

from metrideck import colours

pytest.importorskip("PySide6")

from metrideck.service.theme import desk_stylesheet  # noqa: E402

DOC = Path(__file__).parents[2] / "docs" / "design-system.md"


def _rows(heading):
    section = DOC.read_text(encoding="utf-8").split(heading, 1)[1].split("\n#", 1)[0]
    return [[cell.strip() for cell in line.strip("| ").split("|")] for line in section.splitlines()
            if line.startswith("|") and "#" in line]


def _hex(cell):
    return re.findall(r"#[0-9a-f]{6}", cell)


def test_the_surfaces_are_those_of_the_stylesheet():
    rows = _rows("### Surfaces, Borders & Typography")
    rows = [row for row in rows if "footer_surface" not in row[0]]      # a colour of the plot, not of the stylesheet
    assert len(rows) == 9
    for row in rows:
        for dark, cell in ((True, row[1]), (False, row[2])):
            assert _hex(cell) and all(c in desk_stylesheet(dark) for c in _hex(cell)), row[0]


def test_the_channels_are_those_of_the_colour_list():
    rows = {m.group(1): row for row in _rows("### Semantic Actions & Channel Identity")
            if (m := re.search(r"\(`(ch\d|gen|capture_style)`\)", row[0]))}
    fill = rows.pop("capture_style")
    assert _hex(fill[1]) == _hex(fill[2]) == [colours.CAPTURE_FILL]
    assert set(rows) == {"ch1", "ch2", "ch3", "ch4", "gen"}
    for key, row in rows.items():
        assert _hex(row[1]) == [colours.trace(key, True)], key
        assert _hex(row[2]) == [colours.trace(key, False), colours.text(key, False)], key
