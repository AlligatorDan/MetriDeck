"""MetriDeck's Fusion themes, dark (the default) and light; the tray and MetriDeck share them.

Both palettes are built in full here, never taken from the platform: since Qt 6.5 Fusion's standard palette
follows the operating system's colour scheme, so on a Windows PC in dark mode "the standard palette" is a dark
one, and a light theme built on it left the window, tabs and fields dark while MetriDeck's own painted widgets
(watch tiles, readout cards) turned light. Each switch also sets the application's colour scheme where Qt can
(6.8+), so the window title bar and Qt's own dialogs follow the chosen theme too, and rebuilds every role -
the 3D shades included - so a switch never keeps a role of the theme it left.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

def _set_colour_scheme(app: QApplication, dark: bool) -> None:
    """Tell Qt which scheme the app shows (title bar, native dialogs); Qt older than 6.8 has no setter."""
    setter = getattr(app.styleHints(), "setColorScheme", None)
    if setter is not None:
        setter(Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)


def dark_palette() -> QPalette:
    # QPalette(button) derives every role, the 3D shades included, from that one colour alone (no platform
    # colour), and the roles MetriDeck chooses are then set over it.
    window, base, text = QColor(45, 45, 48), QColor(30, 30, 30), QColor(230, 230, 230)
    accent, disabled = QColor(42, 130, 218), QColor(127, 127, 127)
    p = QPalette(window)
    for role, colour in (
        (QPalette.Window, window), (QPalette.WindowText, text), (QPalette.Base, base),
        (QPalette.AlternateBase, window), (QPalette.ToolTipBase, base), (QPalette.ToolTipText, text),
        (QPalette.Text, text), (QPalette.Button, window), (QPalette.ButtonText, text),
        (QPalette.BrightText, QColor(255, 80, 80)), (QPalette.Link, accent),
        (QPalette.Highlight, accent), (QPalette.HighlightedText, QColor(255, 255, 255)),
        (QPalette.PlaceholderText, disabled),
    ):
        p.setColor(role, colour)
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, disabled)
    p.setColor(QPalette.Disabled, QPalette.Base, window)    # a disabled field is visibly not an input box
    return p


def light_palette() -> QPalette:
    """Fusion's own light palette (Qt 6's colours, every group), written out so it does not depend on the
    operating system's colour scheme."""
    p = QPalette(QColor(0xEF, 0xEF, 0xEF))
    for role, colour in (
        (QPalette.Window, "#efefef"), (QPalette.WindowText, "#000000"), (QPalette.Base, "#ffffff"),
        (QPalette.AlternateBase, "#f7f7f7"), (QPalette.ToolTipBase, "#ffffdc"), (QPalette.ToolTipText, "#000000"),
        (QPalette.Text, "#000000"), (QPalette.Button, "#efefef"), (QPalette.ButtonText, "#000000"),
        (QPalette.BrightText, "#ffffff"), (QPalette.Light, "#ffffff"), (QPalette.Midlight, "#cacaca"),
        (QPalette.Mid, "#b8b8b8"), (QPalette.Dark, "#9f9f9f"), (QPalette.Shadow, "#767676"),
        (QPalette.Highlight, "#308cc6"), (QPalette.HighlightedText, "#ffffff"), (QPalette.Link, "#0000ff"),
        (QPalette.LinkVisited, "#ff00ff"),
    ):
        p.setColor(role, QColor(colour))
    p.setColor(QPalette.PlaceholderText, QColor(0, 0, 0, 128))
    for role, colour in (
        (QPalette.WindowText, "#bebebe"), (QPalette.Text, "#bebebe"), (QPalette.ButtonText, "#bebebe"),
        (QPalette.Base, "#efefef"), (QPalette.Dark, "#bebebe"), (QPalette.Shadow, "#b1b1b1"),
        (QPalette.Highlight, "#919191"),
    ):
        p.setColor(QPalette.Disabled, role, QColor(colour))
    return p


def apply_dark(app: QApplication) -> None:
    _set_colour_scheme(app, True)
    app.setStyle("Fusion")
    app.setPalette(dark_palette())


def apply_light(app: QApplication) -> None:
    _set_colour_scheme(app, False)
    app.setStyle("Fusion")
    app.setPalette(light_palette())
