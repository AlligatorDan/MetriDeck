"""The MetriDeck icon: one multi-size .ico that ships in the wheel, the sdist and the Windows bundle (embedded in
both executables), and that every Qt application MetriDeck starts sets as its window icon."""
import importlib.util
import re
import struct
from pathlib import Path

from metrideck.desk.launch import ICON, apply_app_icon

REPO = Path(__file__).resolve().parents[2]
SIZES = [16, 24, 32, 48, 64, 128, 256]       # what Windows asks for, from the title bar to Explorer's large icons


def _frames(data: bytes) -> list[tuple[int, int]]:
    """(width, bits per pixel) of each image in an .ico file."""
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert (reserved, kind) == (0, 1), "not an .ico file"
    frames = []
    for i in range(count):
        width, _h, _colours, _r, _planes, bpp, size, offset = struct.unpack("<BBBBHHII", data[6 + 16 * i:22 + 16 * i])
        assert offset + size <= len(data), "an image runs past the end of the file"
        frames.append((width or 256, bpp))
    return frames


def test_the_icon_has_every_size_windows_asks_for():
    frames = _frames(ICON.read_bytes())
    assert sorted(width for width, _ in frames) == SIZES
    assert all(bpp == 32 for _, bpp in frames), frames      # with an alpha channel: no black corners


def test_the_icon_ships_in_the_wheel_and_the_sdist_with_its_notice():
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^"metrideck\.desk" = \[[^\]]*"\*\.ico"', pyproject, re.M), "package-data leaves the icon out"
    assert "include src/metrideck/desk/metrideck.ico" in (REPO / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
    assert "NOTICE" in re.search(r"^license-files = (.*)$", pyproject, re.M).group(1)
    assert "metrideck.ico" in (REPO / "NOTICE").read_text(encoding="utf-8")


def test_the_windows_bundle_embeds_the_icon_in_both_executables(tmp_path):
    spec = importlib.util.spec_from_file_location("build_windows_bundle", REPO / "tools" / "build_windows_bundle.py")
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    text = bundle._render_spec(REPO, tmp_path / "entry.py", "MetriDeck-test-win64")
    icon = repr(str(REPO / "src" / "metrideck" / "desk" / "metrideck.ico"))
    assert text.count(f"icon={icon},") == 2                 # MetriDeck.exe and metrideck-cli.exe
    assert f'({icon}, "metrideck/desk")' in text            # and the file, for the app to load at run time


def test_the_desktop_app_sets_every_size_of_the_icon(qtbot):
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    app.setWindowIcon(QIcon())
    apply_app_icon(app)
    assert sorted(s.width() for s in app.windowIcon().availableSizes()) == SIZES
