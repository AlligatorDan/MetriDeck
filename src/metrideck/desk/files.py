"""Files and folders in the programs of the desktop that MetriDeck runs on."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QWidget


def open_path(path: Path | str) -> None:
    """A file in its program, or a folder in the file manager. Raises `OSError`."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"{path} does not exist any more")
    if sys.platform == "win32":
        os.startfile(str(path))
    elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
        raise OSError("no program of this desktop opens it")


def show_in_folder(path: Path | str) -> None:
    """The folder of a file, with the file selected where the file manager can do that. Raises `OSError`."""
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        open_path(Path(path).parent)


# ---- choosing a file or folder -------------------------------------------------------------------------------------
# A window of the system takes every click and key until it is closed, so the Safe State button could not be reached.
# Where there is something to switch off, Qt's own takes its place, which MetriDeck can put the button beside.
_own = False


def use_own_windows(own: bool) -> None:
    global _own
    _own = own


def choose_file(parent: QWidget, title: str, where: str, kinds: str) -> str:
    """A file that exists; empty: none."""
    if _own:
        return _ask(QFileDialog(parent, title, where, kinds), QFileDialog.ExistingFile)
    return QFileDialog.getOpenFileName(parent, title, where, kinds)[0]


def choose_folder(parent: QWidget, title: str, where: str) -> str:
    if _own:
        picker = QFileDialog(parent, title, where)
        picker.setOption(QFileDialog.ShowDirsOnly)
        return _ask(picker, QFileDialog.Directory)
    return QFileDialog.getExistingDirectory(parent, title, where)


def choose_new_file(parent: QWidget, title: str, where: str, kinds: str) -> str:
    """Where to save. It has asked already if a file there is to be replaced."""
    if _own:
        picker = QFileDialog(parent, title, where, kinds)
        picker.setAcceptMode(QFileDialog.AcceptSave)
        ending = re.search(r"\(\*\.([^ )*]+)", kinds)           # (the system's own window adds it too)
        picker.setDefaultSuffix(ending[1] if ending else "")
        return _ask(picker, QFileDialog.AnyFile)
    return QFileDialog.getSaveFileName(parent, title, where, kinds)[0]


def _ask(picker: QFileDialog, mode: QFileDialog.FileMode) -> str:
    picker.setOption(QFileDialog.DontUseNativeDialog)
    picker.setFileMode(mode)
    try:
        return picker.selectedFiles()[0] if picker.exec() and picker.selectedFiles() else ""
    finally:
        picker.deleteLater()
