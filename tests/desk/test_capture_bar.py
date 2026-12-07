"""The capture bar's Name and notes: the one place a person types what the next capture is called."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from freescope.desk import capture_bar, capture_tab  # noqa: E402
from freescope.desk.capture_bar import CaptureMeta  # noqa: E402


def test_next_name_moved():
    assert capture_bar.next_name("Capture 1") == "Capture 2"
    assert capture_bar.next_name("run 009") == "run 010"
    assert capture_bar.next_name("scope") == "scope 2"
    assert capture_tab.next_name is capture_bar.next_name
    assert capture_tab.DEFAULT_NAME == capture_bar.DEFAULT_NAME == "Capture 1"


def test_meta_take_and_advance(qtbot):
    m = CaptureMeta("Fluke 123 1")
    qtbot.addWidget(m)
    assert m.take() == ("Fluke 123 1", "")
    m.advance("Fluke 123 1")
    assert m.name_edit.text() == "Fluke 123 2"


def test_meta_take_strips_and_defaults_when_blank(qtbot):
    m = CaptureMeta("Fluke 123 1")
    qtbot.addWidget(m)
    m.name_edit.setText("  Bench 7  ")
    m.notes_edit.setText(" probe x10 ")
    assert m.take() == ("Bench 7", " probe x10 ")
    m.name_edit.setText("   ")
    assert m.take() == ("Fluke 123 1", " probe x10 ")


def test_meta_advance_leaves_an_edited_name_alone(qtbot):
    m = CaptureMeta("Fluke 123 1")
    qtbot.addWidget(m)
    m.name_edit.setText("Renamed while saving")
    m.advance("Fluke 123 1")
    assert m.name_edit.text() == "Renamed while saving"


def test_meta_placeholder_and_tooltip(qtbot):
    m = CaptureMeta("Fluke 123 1")
    qtbot.addWidget(m)
    assert m.notes_edit.placeholderText() == "notes (optional)"
    assert "counts up" in m.name_edit.toolTip()
