from PySide6.QtCore import QSize
from PySide6.QtGui import QColor

from freescope.desk import colours
from freescope.desk.swatch import channel_icon, channel_slots, channels_icon, swatch_icon

SLOT1, SLOT2 = (5, 5), (17, 5)          # slot centres in a 24 x 10 two-slot icon (10 px slots, 2 px gap)


def _px(icon, size, xy) -> QColor:
    return icon.pixmap(size).toImage().pixelColor(*xy)


def test_two_channels_side_by_side(qapp):
    icon = channels_icon([1, 2], True)
    assert _px(icon, QSize(24, 10), SLOT1).name() == "#f2c744"
    assert _px(icon, QSize(24, 10), SLOT2).name() == "#3fc1f5"


def test_ch2_only_keeps_its_slot(qapp):
    icon = channels_icon([2], True)
    assert _px(icon, QSize(24, 10), SLOT1).alpha() == 0
    assert _px(icon, QSize(24, 10), SLOT2).name() == "#3fc1f5"


def test_light_theme_and_unknown_channel(qapp):
    assert _px(channels_icon([1], False), QSize(24, 10), SLOT1).name() == "#b8860b"
    # a channel beyond 2 widens the icon to four slots: channel 3 sits in its own slot 3, not the first free one
    assert channel_slots([3], False) == [None, None, colours.trace(3, False), None]


def test_channel_slots():
    assert channel_slots([1, 2], True) == [colours.trace(1, True), colours.trace(2, True)]
    assert channel_slots([1, 2, 3, 4], True) == [colours.trace(n, True) for n in (1, 2, 3, 4)]
    assert channel_slots([2], True) == [None, colours.trace(2, True)]
    assert channel_slots([], True) == [None, None]


def test_four_slot_icon_keeps_each_channel_in_its_slot(qapp):
    icon = channels_icon([1, 2, 3, 4], True)
    size = QSize(46, 10)                # four 10 px slots and three 2 px gaps
    for n, xy in zip((1, 2, 3, 4), [(5, 5), (17, 5), (29, 5), (41, 5)]):
        assert _px(icon, size, xy).name() == colours.trace(n, True)


def test_single_channel_icon(qapp):
    assert _px(channel_icon(2, False), QSize(10, 10), (5, 5)).name() == "#0077aa"
    assert channel_icon(None, True).isNull()
    assert channels_icon([], True).pixmap(QSize(24, 10)).toImage().pixelColor(*SLOT1).alpha() == 0


def test_swatch_icon_none_slot_is_empty(qapp):
    icon = swatch_icon([None, "#ff0000"])
    assert _px(icon, QSize(22, 10), SLOT1).alpha() == 0
    assert _px(icon, QSize(22, 10), SLOT2).name() == "#ff0000"


def test_selected_row_keeps_the_colour(qapp):
    from PySide6.QtGui import QIcon
    for mode in (QIcon.Selected, QIcon.Active):
        img = channels_icon([1, 2], True).pixmap(QSize(24, 10), mode).toImage()
        assert img.pixelColor(*SLOT2).name() == "#3fc1f5"
