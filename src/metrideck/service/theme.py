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


def desk_stylesheet(dark: bool) -> str:
    """Cohesive modern instrument styling (dark & light) layered cleanly over Fusion palettes.

    Scoped carefully so custom per-widget accents (Capture blue, Live green, channel titles,
    readout cards, DeskStatusBar tints) stay intact while cards, tabs, inputs, and scrollbars
    share one crisp surface hierarchy."""
    if dark:
        bg = "#1b1d22"
        surface = "#232730"
        recessed = "#15171c"
        border = "#323744"
        border_subtle = "#282c36"
        fg = "#e6e9ef"
        muted = "#949cab"
        btn_bg = "#272b35"
        btn_hover = "#313643"
        btn_pressed = "#1f232c"
        accent = "#3b82f6"
        scroll_handle = "#3d4352"
        scroll_hover = "#525a6e"
        ch1, ch2, ch3, ch4, gen = "#f2c744", "#3fc1f5", "#5fd38d", "#ff8c69", "#e070d8"
    else:
        bg = "#efefef"
        surface = "#ffffff"
        recessed = "#f8f9fb"
        border = "#cfd5df"
        border_subtle = "#dce1e8"
        fg = "#181c24"
        muted = "#5c6474"
        btn_bg = "#ffffff"
        btn_hover = "#f0f3f7"
        btn_pressed = "#e3e8ef"
        accent = "#1f6fbf"
        scroll_handle = "#c2c9d6"
        scroll_hover = "#9ea8ba"
        ch1, ch2, ch3, ch4, gen = "#b8860b", "#0077aa", "#1d8a4c", "#c2502b", "#a0309a"

    # Fusion draws the frame of a box darker than the window: on a dark one it cannot be seen
    ticks = f"""
QCheckBox::indicator:unchecked {{
    width: 12px;
    height: 12px;
    border: 1px solid {muted};
    border-radius: 2px;
}}
QCheckBox::indicator:unchecked:disabled {{
    border-color: {border};
}}
""" if dark else ""
    return ticks + f"""
QMainWindow, QDialog {{
    background-color: {bg};
}}
QTabWidget::pane {{
    border: none;
    border-top: 1px solid {border_subtle};
    background-color: {bg};
}}
QTabBar::tab {{
    background: transparent;
    color: {muted};
    padding: 6px 14px;
    margin-right: 2px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: 500;
}}
QTabBar::tab:hover {{
    color: {fg};
}}
QTabBar::tab:selected {{
    color: {fg};
    font-weight: 600;
    border-bottom: 2px solid {accent};
}}
QGroupBox {{
    background-color: {surface};
    border: 1px solid {border};
    border-radius: 6px;
    margin-top: 12px;
    padding: 12px 4px 6px 4px;
    font-weight: 600;
}}
QGroupBox[accent="ch1"] {{ border-left: 3px solid {ch1}; }}
QGroupBox[accent="ch2"] {{ border-left: 3px solid {ch2}; }}
QGroupBox[accent="ch3"] {{ border-left: 3px solid {ch3}; }}
QGroupBox[accent="ch4"] {{ border-left: 3px solid {ch4}; }}
QGroupBox[accent="gen"] {{ border-left: 3px solid {gen}; }}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    top: 2px;
    padding: 0 5px;
    background-color: {surface};
}}
QPushButton {{
    background-color: {btn_bg};
    color: {fg};
    border: 1px solid {border};
    border-radius: 5px;
    padding: 3px 5px;
}}
QPushButton:hover {{
    background-color: {btn_hover};
}}
QPushButton:pressed {{
    background-color: {btn_pressed};
}}
QPushButton:disabled {{
    color: {muted};
    background-color: {recessed};
    border-color: {border_subtle};
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {recessed};
    color: {fg};
    border: 1px solid {border};
    border-radius: 4px;
    padding: 3px 5px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {accent};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background-color: {bg};
    color: {muted};
}}
QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
QTableWidget, QTableView, QListWidget, QPlainTextEdit {{
    background-color: {recessed};
    color: {fg};
    border: 1px solid {border};
    border-radius: 6px;
    gridline-color: {border_subtle};
    outline: none;
}}
QTableWidget::item, QTableView::item {{
    padding: 3px 6px;
    border-bottom: 1px solid {border_subtle};
}}
QTableWidget::item:selected, QTableView::item:selected, QListWidget::item:selected {{
    background-color: {btn_hover};
    color: {fg};
}}
QListWidget::item {{
    padding: 3px 6px;
    border-radius: 3px;
}}
QHeaderView {{
    background-color: {surface};
}}
QHeaderView::section {{
    background-color: {surface};
    color: {muted};
    border: none;
    border-bottom: 1px solid {border};
    border-right: 1px solid {border_subtle};
    padding: 4px 8px;
    font-weight: 600;
    font-size: 8.5pt;
}}
QHeaderView::section:last {{
    border-right: none;
}}
QTableWidget#flukeKVTable {{
    background: transparent;
    border: none;
    border-radius: 0px;
    gridline-color: transparent;
    outline: none;
}}
QTableWidget#flukeKVTable::item {{
    border: none;
    padding: 0px;
    background: transparent;
}}
QTableWidget#flukeKVTable QHeaderView {{
    background: transparent;
}}
QTableWidget#flukeKVTable QHeaderView::section {{
    background: transparent;
    color: {muted};
    border: none;
    border-bottom: 1px solid {border_subtle};
    padding: 1px 6px 3px 6px;
    font-weight: 600;
    font-size: 8.5pt;
    text-align: left;
}}
QSplitter::handle {{
    background-color: {border_subtle};
}}
QSplitter::handle:horizontal {{
    width: 2px;
}}
QSplitter::handle:vertical {{
    height: 2px;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 0;
}}
QScrollBar::handle:vertical {{
    background: {scroll_handle};
    border-radius: 4px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{
    background: {scroll_hover};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 0 2px;
}}
QScrollBar::handle:horizontal {{
    background: {scroll_handle};
    border-radius: 4px;
    min-width: 24px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {scroll_hover};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}
"""


def apply_dark(app: QApplication) -> None:
    _set_colour_scheme(app, True)
    app.setStyle("Fusion")
    app.setPalette(dark_palette())


def apply_light(app: QApplication) -> None:
    _set_colour_scheme(app, False)
    app.setStyle("Fusion")
    app.setPalette(light_palette())
