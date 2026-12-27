"""What the window's stylesheet does to ticks and fields, in both themes: what can be clicked is seen, what cannot looks so."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLineEdit  # noqa: E402

from metrideck.desk import colours  # noqa: E402
from metrideck.service.theme import apply_dark, apply_light, desk_stylesheet  # noqa: E402


@pytest.fixture(params=[True, False], ids=["dark", "light"])
def shown(request, qtbot):
    """`shown(widget)`: a picture of it in a window of that theme, and the colour of the window."""
    app = QApplication.instance()
    (apply_dark if request.param else apply_light)(app)

    def show(widget):
        dialog = QDialog()
        qtbot.addWidget(dialog)
        dialog.setStyleSheet(desk_stylesheet(request.param))
        QHBoxLayout(dialog).addWidget(widget)
        dialog.show()
        QApplication.processEvents()
        return widget.grab().toImage(), dialog.grab().toImage().pixelColor(2, 2).name()
    yield show
    apply_dark(app)


def test_a_box_without_a_tick_can_be_seen(shown):
    box, window = shown(QCheckBox())
    best = max(colours.contrast(box.pixelColor(x, box.height() // 2).name(), window) for x in range(min(20, box.width())))
    assert best >= 1.4


@pytest.mark.parametrize("make", [lambda: QLineEdit("40"), QComboBox])
def test_a_field_that_is_off_looks_so(shown, make):
    def middle(on: bool) -> str:
        field = make()
        field.setEnabled(on)
        picture, _window = shown(field)
        return picture.pixelColor(picture.width() // 2, picture.height() // 2).name()
    assert middle(True) != middle(False)
