import pytest

from metrideck.desk import colours as c

KEYS = ("ch1", "ch2", "gen", "green", "amber", "red")


def test_spec_values():
    assert [c.trace(k, True) for k in KEYS] == ["#f2c744", "#3fc1f5", "#e070d8", "#3cb44b", "#f5a623", "#dc3c3c"]
    assert [c.trace(k, False) for k in KEYS] == ["#b8860b", "#0077aa", "#a0309a", "#3cb44b", "#f5a623", "#dc3c3c"]
    assert [c.text(k, True) for k in KEYS] == ["#f2c744", "#3fc1f5", "#e070d8", "#5cd06a", "#f5a623", "#ff8080"]
    assert [c.text(k, False) for k in KEYS] == ["#8a6500", "#00628c", "#8a2585", "#186a3a", "#8a5a00", "#a8321f"]
    assert c.text(1, True) == "#f2c744" and c.trace(2, False) == "#0077aa"
    assert c.trace_colours(True) == {1: "#f2c744", 2: "#3fc1f5", 3: "#5fd38d", 4: "#ff8c69"}
    assert c.trace_colours(False) == {1: "#b8860b", 2: "#0077aa", 3: "#1d8a4c", 4: "#c2502b"}


def test_contrast_maths():
    assert round(c.contrast("#ffffff", "#000000"), 1) == 21.0
    assert c.contrast("#000000", "#ffffff") == c.contrast("#ffffff", "#000000")
    assert c.blend("#ff0000", "#000000", 0.5) == "#800000"
    assert c.blend("#123456", "#abcdef", 0.0) == "#abcdef"


@pytest.mark.parametrize("dark", [True, False])
def test_text_on_window(dark):
    for k in KEYS:
        assert c.contrast(c.text(k, dark), c.WINDOW[dark]) >= 4.5, k
    assert c.contrast(c.muted(dark), c.WINDOW[dark]) >= 4.5


@pytest.mark.parametrize("dark", [True, False])
def test_status_text_on_its_tint(dark):
    for k in ("green", "amber", "red"):
        bg = c.blend(c.trace(k, dark), c.WINDOW[dark], c.APP_TINT)
        assert c.contrast(c.text(k, dark), bg) >= 4.5, k


def test_report_rows_on_their_tint():
    for ch in (1, 2):
        bg = c.blend(c.trace(ch, False), "#ffffff", c.REPORT_TINT)
        assert c.contrast(c.text(ch, False), bg) >= 4.5


def test_white_on_button_fills_and_ring():
    for fill in (c.CAPTURE_FILL, c.CAPTURE_HOVER, c.CAPTURE_PRESSED, c.LIVE_FILL):
        assert c.contrast("#ffffff", fill) >= 4.5, fill
    for dark in (True, False):
        assert c.contrast(c.RING[dark], c.WINDOW[dark]) >= 3.0


def test_styles():
    assert c.style("amber", False) == "color: #8a5a00;"
    assert c.style("muted", True) == f"color: {c.muted(True)};"
    assert c.style(None, True) == ""


def test_unknown_channel_is_grey():
    assert c.trace(5, True) == c.GREY and c.text(5, False) == c.muted(False)


def test_malformed_key_is_grey():
    assert c.trace([1], True) == c.GREY and c.text({"a": 1}, False) == c.muted(False)


def test_four_trace_colours_distinct():
    for dark in (True, False):
        colours = c.trace_colours(dark)
        assert set(colours) == {1, 2, 3, 4}
        assert len(set(colours.values())) == 4 and c.GREY not in colours.values()


@pytest.mark.parametrize("dark", [True, False])
def test_channel_3_and_4_text_readable_on_window(dark):
    for ch in (3, 4):
        assert c.contrast(c.text(ch, dark), c.WINDOW[dark]) >= 4.5, ch


@pytest.mark.parametrize("dark", [True, False])
def test_math_colours_contrast(dark):
    from metrideck.desk.plot import CURSOR_COLOURS, _THEMES

    bg = _THEMES[dark][0]
    mine = [c.math_colour(m, dark) for m in ("M1", "M2", "M3", "M4")]
    assert len(set(mine)) == 4
    others = list(c.trace_colours(dark).values()) + list(CURSOR_COLOURS[dark])
    for m in mine:
        assert c.contrast(m, bg) >= 3.0, m
        assert m not in others, m
    assert mine[0] == ("#e070d8" if dark else "#8a2585")
    assert c.math_colour("M9", dark) == c.GREY
