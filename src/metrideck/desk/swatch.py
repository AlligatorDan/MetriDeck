"""Small round colour swatches for list, combo and table items (the channel's colour beside its name)."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from .. import colours

GAP = 2                                 # px between two swatches


def swatch_icon(fills: list[str | None], size: QSize = QSize(10, 10)) -> QIcon:
    """One filled circle per entry, side by side in equal slots `size.height()` px wide; None leaves a slot empty."""
    d = size.height()
    pm = QPixmap(max(1, len(fills) * (d + GAP) - GAP), d)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    for i, fill in enumerate(fills):
        if fill:
            p.setBrush(QColor(fill))
            p.drawEllipse(i * (d + GAP), 0, d, d)
    p.end()
    icon = QIcon(pm)
    for mode in (QIcon.Selected, QIcon.Active):     # not tinted by the selection highlight on a selected row
        icon.addPixmap(pm, mode)
    return icon


def channel_icon(ch: int | None, dark: bool) -> QIcon:
    """The channel's swatch; an empty icon when there is no channel."""
    return QIcon() if ch is None else swatch_icon([colours.trace(ch, dark)])


def channel_slots(chs: list[int], dark: bool) -> list[str | None]:
    """Two slots when every channel is 1 or 2, else four: each channel in the slot of its own number, so a
    row's swatches line up whichever channels it has. Empty slots are None."""
    slots: list[str | None] = [None] * (2 if all(ch <= 2 for ch in chs) else 4)
    for ch in chs:
        if 1 <= ch <= len(slots):
            slots[ch - 1] = colours.trace(ch, dark)
    return slots


def channels_icon(chs: list[int], dark: bool) -> QIcon:
    return swatch_icon(channel_slots(chs, dark))
