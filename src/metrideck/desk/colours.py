"""Every colour MetriDeck uses for meaning, as plain hex strings (no Qt: the report and the tests use it too).

Each meaning has a trace/fill colour (lines, dots, swatches) and a separate text colour, for the dark and the
light theme: several trace colours are too pale to read as text on the light window.
"""
from __future__ import annotations

# key: ((trace dark, trace light), (text dark, text light))
_COLOURS = {
    "ch1": (("#f2c744", "#b8860b"), ("#f2c744", "#8a6500")),
    "ch2": (("#3fc1f5", "#0077aa"), ("#3fc1f5", "#00628c")),
    "ch3": (("#5fd38d", "#1d8a4c"), ("#5fd38d", "#17703d")),     # a meter's C (a four-input meter)
    "ch4": (("#ff8c69", "#c2502b"), ("#ff8c69", "#a3411f")),     # a meter's D
    "gen": (("#e070d8", "#a0309a"), ("#e070d8", "#8a2585")),
    "green": (("#3cb44b", "#3cb44b"), ("#5cd06a", "#186a3a")),     # free / Live running
    "amber": (("#f5a623", "#f5a623"), ("#f5a623", "#8a5a00")),     # in use / warning
    "red": (("#dc3c3c", "#dc3c3c"), ("#ff8080", "#a8321f")),       # not running / not connected / error
}
WINDOW = {True: "#2d2d30", False: "#efefef"}       # the window (and button) background of each theme
GREY = "#888888"                                   # a channel with no colour of its own
_MUTED = {True: "#9a9a9a", False: "#5f5f5f"}

APP_TINT = 0.12                                    # the status bar's tint of its state colour
REPORT_TINT = 0.10                                 # the report's key-number rows, over white
CAPTURE_FILL, CAPTURE_HOVER, CAPTURE_PRESSED = "#1f6fbf", "#1a5fa6", "#164f8a"
LIVE_FILL = "#237a49"
RING = {True: "#ffffff", False: "#000000"}         # keyboard focus ring on a filled button
# a two-way toggle (Scope view | Fit signals): the active side inverted, so it reads at a glance without a
# colour that already means something here. (fill, text) per theme; the inactive side: (fill, text, border)
TOGGLE_ON = {True: ("#dcdcdc", "#1e1e1e"), False: ("#3a3a3a", "#ffffff")}
TOGGLE_OFF = {True: ("#3a3a3d", "#dcdcdc", "#5a5a5e"), False: ("#f8f8f8", "#202020", "#a0a0a0")}
TOGGLE_HOVER = {True: "#47474b", False: "#e2e2e2"}


def _key(key) -> str | None:
    """'ch1' for 1; a string as is; anything else (a malformed sidecar's list, say) matches nothing."""
    if isinstance(key, int):
        return f"ch{key}"
    return key if isinstance(key, str) else None


def trace(key, dark: bool) -> str:
    """The line/fill colour of `key` ('ch1', 'gen', 'amber', … or a channel number)."""
    c = _COLOURS.get(_key(key))
    return c[0][0 if dark else 1] if c else GREY


def text(key, dark: bool) -> str:
    """The text colour of `key`, readable on that theme's window."""
    c = _COLOURS.get(_key(key))
    return c[1][0 if dark else 1] if c else muted(dark)


def muted(dark: bool) -> str:
    return _MUTED[dark]


def trace_colours(dark: bool) -> dict[int, str]:
    """The line colour of each channel a scope or meter can have (1 to 4)."""
    return {ch: trace(ch, dark) for ch in (1, 2, 3, 4)}


# the four math channels' curve colours (dark, light): M1 is the colour the old A - B curve had; none is a
# channel or cursor colour, and each stands out from the plot background (3:1 or better)
MATH_COLOURS = {
    "M1": ("#e070d8", "#8a2585"),
    "M2": ("#b48cff", "#6a3fc0"),
    "M3": ("#ff6f91", "#b3264f"),
    "M4": ("#7ee8d0", "#0f7a6a"),
}


def math_colour(mid: str, dark: bool) -> str:
    """The curve (and column header) colour of math channel `mid`; grey for an unknown id."""
    c = MATH_COLOURS.get(mid)
    return c[0 if dark else 1] if c else GREY


def style(key, dark: bool) -> str:
    """A label stylesheet in `key`'s text colour; 'muted' is the quiet grey, None no colour at all."""
    if key is None:
        return ""
    return f"color: {muted(dark) if key == 'muted' else text(key, dark)};"


def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(h: str) -> float:
    def lin(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(v) for v in _rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(fg: str, bg: str) -> float:
    """WCAG 2.x contrast ratio (1 to 21)."""
    a, b = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def blend(fg: str, bg: str, alpha: float) -> str:
    """`fg` laid over `bg` at `alpha` (0 = bg, 1 = fg), as #rrggbb."""
    f, b = _rgb(fg), _rgb(bg)
    return "#" + "".join(f"{round(b[i] + (f[i] - b[i]) * alpha):02x}" for i in range(3))


def danger_button(padding: str = "6px 14px") -> str:
    """The stylesheet of a button that switches off or stops something: the same in both themes."""
    return ("QPushButton { background: #c93b3b; color: #ffffff; border: 1px solid #a82d2d; border-radius: 6px; "
            f"padding: {padding}; font-weight: 600; }}"
            "QPushButton:hover { background: #dc4646; }"
            "QPushButton:pressed { background: #a82d2d; }")
