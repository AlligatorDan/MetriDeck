"""Small round colour swatches for list, combo and table items (the channel's colour beside its name)."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from . import colours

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


def channels_icon(chs: list[int], dark: bool) -> QIcon:
    """Two slots, CH1's then CH2's, so rows line up whichever channels they have. Any other channel takes
    the first free slot, in grey."""
    slots: list[str | None] = [None, None]
    for ch in chs:
        if ch in (1, 2):
            slots[ch - 1] = colours.trace(ch, dark)
    for ch in chs:
        if ch not in (1, 2) and None in slots:
            slots[slots.index(None)] = colours.trace(ch, dark)
    return swatch_icon(slots)
