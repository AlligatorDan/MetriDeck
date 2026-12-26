"""Description files on the disk: taking one into the profile folder, seeing that one has changed, and which are missing."""
from __future__ import annotations

import json
import os
import shutil

import pytest

from metrideck.auxio import files
from metrideck.auxio.files import file_has_changed, left_out, take_in
from metrideck.auxio.profile import load_io_profile
from metrideck.drivers.loader import REGISTRY
from metrideck.instruments.models import get_model

from .rig import MODBUS, TEXT


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """The profile folder, which is not there yet."""
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(tmp_path / "profiles"))
    REGISTRY.reload()
    yield tmp_path / "profiles"
    monkeypatch.delenv("METRIDECK_PROFILES_DIR")
    REGISTRY.reload()


@pytest.fixture
def download(tmp_path):
    """`download(text)`: a file somewhere else."""
    (tmp_path / "Downloads").mkdir()

    def save(text: str = TEXT, name: str = "fixture.yaml"):
        path = tmp_path / "Downloads" / name
        path.write_text(text, "utf-8")
        return path
    return save


# ---- taking one in -----------------------------------------------------------------------------------------------
def test_a_file_is_copied_into_the_folder_and_its_board_is_known_at_once(folder, download):
    profile = take_in(download())
    assert profile.id == "bench-fixture" and profile.source == str(folder / "fixture.yaml")
    assert (folder / "fixture.yaml").read_text("utf-8") == TEXT and get_model("bench-fixture") is not None
    assert os.listdir(folder) == ["fixture.yaml"], "nothing else is left there"


@pytest.mark.parametrize("text, words", [
    (TEXT.replace("safe: off", "safe: maybe"), "maybe"), ("outputs: [", "not valid YAML"),
    ("archetype: power-supply\nid: x\n", "archetype")])
def test_a_file_with_a_mistake_is_not_copied(folder, download, text, words):
    with pytest.raises(ValueError, match=words):
        take_in(download(text))
    assert not folder.exists()


def test_a_file_that_is_no_text_or_not_there(folder, tmp_path):
    (tmp_path / "photo.yaml").write_bytes(b"\xff\xd8\xff\xe0 no text")
    for path in (tmp_path / "photo.yaml", tmp_path / "missing.yaml", tmp_path):
        with pytest.raises(ValueError, match="cannot be read"):
            take_in(path)


def test_the_same_file_again_changes_nothing(folder, download):
    take_in(download())
    before = (folder / "fixture.yaml").stat().st_mtime_ns
    assert take_in(download()).id == "bench-fixture" and (folder / "fixture.yaml").stat().st_mtime_ns == before
    assert take_in(folder / "fixture.yaml").id == "bench-fixture"


def test_one_that_is_there_is_replaced_only_if_that_is_wanted(folder, download):
    take_in(download())
    new = download(TEXT.replace("Bench fixture (Mega)", "Fixture, new"))
    with pytest.raises(FileExistsError) as caught:
        take_in(new)
    assert caught.value.filename == str(folder / "fixture.yaml")
    assert (folder / "fixture.yaml").read_text("utf-8") == TEXT and get_model("bench-fixture").display_name != "Fixture, new"
    assert take_in(new, replace=True).display_name == "Fixture, new" == get_model("bench-fixture").display_name


def test_another_file_has_that_id_already(folder, download):
    take_in(download())
    with pytest.raises(ValueError, match="second.yaml.*bench-fixture.*fixture.yaml"):
        take_in(download(name="second.yaml"))
    assert os.listdir(folder) == ["fixture.yaml"]


def test_a_file_of_that_name_is_of_another_board(folder, download):
    """Replacing it would leave the other board without a description."""
    take_in(download())
    with pytest.raises(ValueError, match="fixture.yaml.*bench-fixture.*relay-module"):
        take_in(download(MODBUS), replace=True)
    assert (folder / "fixture.yaml").read_text("utf-8") == TEXT


def test_a_broken_file_of_that_name_can_be_replaced(folder, download):
    folder.mkdir()
    (folder / "fixture.yaml").write_text("id: bench-fixture\noutputs: [", "utf-8")
    with pytest.raises(FileExistsError):
        take_in(download())
    assert take_in(download(), replace=True).id == "bench-fixture"


@pytest.mark.parametrize("ident", ["fluke123", "siglent-spd3303x"])
def test_the_id_of_something_that_metrideck_brings_with_it(folder, download, ident):
    with pytest.raises(ValueError, match=ident):
        take_in(download(TEXT.replace("id: bench-fixture", f"id: {ident}")))
    assert not folder.exists() or os.listdir(folder) == []


def test_a_name_that_would_not_be_looked_at_gets_another_ending(folder, download):
    assert take_in(download(name="fixture.yaml.txt")).source == str(folder / "fixture.yaml")
    assert take_in(download(MODBUS, name="relays.YML")).source.endswith(("relays.YML", "relays.yml"))
    assert get_model("relay-module") is not None


def test_a_copy_that_fails_leaves_the_old_file_whole(folder, download, monkeypatch):
    take_in(download())

    def fails(_source, target):
        with open(target, "w") as half:
            half.write("format: 1")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(files.shutil, "copyfile", fails)
    with pytest.raises(OSError, match="No space left"):
        take_in(download(TEXT.replace("(Mega)", "(Uno)")), replace=True)
    assert (folder / "fixture.yaml").read_text("utf-8") == TEXT and os.listdir(folder) == ["fixture.yaml"]


# ---- has it changed? ---------------------------------------------------------------------------------------------
def test_a_file_that_was_changed(folder, download):
    profile = take_in(download())
    path = folder / "fixture.yaml"
    assert not file_has_changed(profile) and not file_has_changed(profile.with_options({"timeout_s": 3}))
    path.write_text(TEXT + "\n# a remark\n", "utf-8")
    assert file_has_changed(profile) and not file_has_changed(load_io_profile(path))
    path.write_text(TEXT, "utf-8")
    assert not file_has_changed(profile)


def test_a_file_that_is_gone_has_not_changed(folder, download):
    profile = take_in(download())
    shutil.move(folder / "fixture.yaml", folder / "fixture.bak")
    assert not file_has_changed(profile)


# ---- boards of the list that cannot be used for want of it ---------------------------------------------------------
@pytest.fixture
def listed(tmp_path, monkeypatch):
    """`listed(entry, ...)`: what is in the instrument list."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))

    def write(*entries: dict) -> None:
        (tmp_path / "instruments.json").write_text(json.dumps({"format": 1, "instruments": list(entries)}), "utf-8")
    return write


FIXTURE = {"id": "fixture", "model": "bench-fixture", "port": "COM7"}


def test_a_board_whose_file_has_a_mistake_is_named_with_it(folder, listed):
    folder.mkdir()
    (folder / "mega.yaml").write_text(TEXT.replace("safe: off", "safe: maybe"), "utf-8")
    listed(FIXTURE)
    REGISTRY.reload()
    (one,) = left_out()
    assert (one.ident, one.model, one.endpoint, one.file) == ("fixture", "bench-fixture", "COM7", folder / "mega.yaml")
    assert "maybe" in one.why


def test_even_if_the_file_is_not_even_yaml(folder, listed):
    folder.mkdir()
    (folder / "mega.yaml").write_text(TEXT + "\noops: [", "utf-8")
    listed(FIXTURE)
    REGISTRY.reload()
    (one,) = left_out()
    assert one.file == folder / "mega.yaml" and "not valid YAML" in one.why


def test_a_board_whose_file_is_gone(folder, listed):
    listed(FIXTURE)
    (one,) = left_out()
    assert one.file is None and "bench-fixture" in one.why and str(folder) in one.why


def test_nothing_is_left_out(folder, listed, download):
    take_in(download())
    listed(FIXTURE, {"id": "fluke123", "model": "fluke123", "port": "COM6"}, "no entry", {"id": 5}, {"model": "x"})
    assert left_out() == []
    (folder.parent / "instruments.json").write_text("{", "utf-8")
    assert left_out() == []
    (folder.parent / "instruments.json").unlink()
    assert left_out() == []


def test_one_that_was_corrected_is_not_left_out_any_more(folder, listed, download):
    listed(FIXTURE)
    assert len(left_out()) == 1
    folder.mkdir()
    shutil.copy(download(), folder / "fixture.yaml")
    assert left_out() == [] and get_model("bench-fixture") is not None
