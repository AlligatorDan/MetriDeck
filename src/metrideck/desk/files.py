"""Files and folders in the programs of the desktop that MetriDeck runs on."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices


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
