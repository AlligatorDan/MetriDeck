"""Files and folders open on Windows, macOS and Linux."""
import pytest

pytest.importorskip("PySide6")

from metrideck.desk import files  # noqa: E402


@pytest.fixture
def system(monkeypatch):
    """`system(name, opens)`: that desktop, and what was asked of it."""
    asked = []

    def set_to(name, opens=True):
        monkeypatch.setattr(files.sys, "platform", name)
        monkeypatch.setattr(files.os, "startfile", lambda p: asked.append(("startfile", p)), raising=False)
        monkeypatch.setattr(files.subprocess, "Popen", lambda args: asked.append(tuple(args)))
        monkeypatch.setattr(files.QDesktopServices, "openUrl",
                            lambda url: asked.append(("url", url.toLocalFile())) or opens)
        return asked

    return set_to


@pytest.mark.parametrize("name, tool", [("win32", "startfile"), ("darwin", "url"), ("linux", "url")])
def test_open_path(system, tmp_path, name, tool):
    asked = system(name)
    files.open_path(tmp_path)
    (used, path), = asked
    assert used == tool and files.Path(path) == tmp_path


@pytest.mark.parametrize("name", ["win32", "darwin", "linux"])
def test_show_in_folder(system, tmp_path, name):
    path = tmp_path / "log.csv"
    path.write_text("x")
    asked = system(name)
    files.show_in_folder(path)
    wanted = {"win32": ("explorer", "/select,", str(path)), "darwin": ("open", "-R", str(path)),
              "linux": ("url", tmp_path.as_posix())}
    assert asked == [wanted[name]]


def test_what_cannot_be_opened_is_said(system, tmp_path):
    asked = system("linux", opens=False)
    with pytest.raises(OSError, match="does not exist"):
        files.open_path(tmp_path / "gone.xlsx")
    assert asked == []
    with pytest.raises(OSError, match="no program"):
        files.open_path(tmp_path)
