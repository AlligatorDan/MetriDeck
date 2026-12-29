"""Description files on the disk: taking one into the profile folder, seeing that one has changed, and which are missing."""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .profile import IoProfile, fingerprint, io_profile_from_text, load_io_profile

ENDINGS = (".yaml", ".yml")         # what is looked at in the profile folder


# ---- one that is in use ----------------------------------------------------------------------------------------
def text_now(profile: IoProfile) -> str | None:
    """What its description file says now. None: it is gone, or there never was one."""
    try:
        return Path(profile.source).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def file_has_changed(profile: IoProfile) -> bool:
    text = text_now(profile)
    return text is not None and fingerprint(text) != profile.fingerprint


def file_is_gone(profile: IoProfile) -> bool:
    """There was a description file, and it was deleted, moved or renamed since. (Not: it cannot be read just now.)"""
    path = Path(profile.source)
    try:
        return path.is_absolute() and path.parent.is_dir() and not path.exists()
    except (OSError, ValueError):
        return False


def as_it_is_now(profile: IoProfile) -> IoProfile:
    """By its file, which may have been changed since this process has read it. `ValueError`: it cannot be used."""
    text = text_now(profile)
    if text is None or text == profile.text:
        return profile
    now = io_profile_from_text(text, source=profile.source)
    if now.id != profile.id:
        raise ValueError(f"{profile.source} describes {now.id!r} now, and no longer {profile.id!r}")
    return now


# ---- a new one --------------------------------------------------------------------------------------------------
def take_in(path: Path, *, replace: bool = False) -> IoProfile:
    """Check the description file at `path` and copy it into the profile folder: from there every MetriDeck program knows
    its board. `ValueError`: it cannot be used, and why. `FileExistsError`: the folder has a file of that name that says
    something else (`replace`: then the new one takes its place)."""
    from ..drivers.loader import REGISTRY, user_profiles_dir

    path, folder = Path(path), user_profiles_dir()
    profile = _checked(path)
    while path.suffix.lower() not in ENDINGS and Path(path.stem).suffix.lower() in ENDINGS:
        path = path.with_name(path.stem)            # ("fixture.yaml.txt", as some editors save it)
    target = folder / (path.name if path.suffix.lower() in ENDINGS else f"{path.name}.yaml")
    source = Path(profile.source)
    _refuse_a_second_one(profile, target)
    if not target.exists() or target.read_bytes() != source.read_bytes():
        if target.exists() and not replace:
            raise FileExistsError(17, "there is a file of that name already", str(target))
        folder.mkdir(parents=True, exist_ok=True)
        half = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            shutil.copyfile(source, half)
            os.replace(half, target)
        finally:
            half.unlink(missing_ok=True)
    REGISTRY.reload()
    return load_io_profile(target)


def _checked(path: Path) -> IoProfile:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path} cannot be read: {exc}") from exc
    return io_profile_from_text(text, source=str(path))


def _refuse_a_second_one(profile: IoProfile, target: Path) -> None:
    """Two files of one id: which one counts would be left to chance."""
    from ..drivers.loader import REGISTRY
    from ..instruments.models import get_model

    for other in _files():
        ident = _id_in(other)
        if other.name.lower() != target.name.lower():
            if ident == profile.id:
                raise ValueError(f"{Path(profile.source).name} describes {ident!r}, and so does {other} already: give it "
                                 "another id, or change that file")
        elif ident not in (None, profile.id):
            raise ValueError(f"{other} is the file of another board, {ident!r}, and not of {profile.id!r}: rename one of the "
                             "two files")
    registration, model = REGISTRY.get(profile.id), get_model(profile.id)
    if model is not None and (registration is None or not registration.source.startswith("user-yaml")):
        raise ValueError(f"{profile.id!r} is the id of the {model.display_name}, which MetriDeck knows already: give the board "
                         "another one")


def _files() -> list[Path]:
    from ..drivers.loader import user_profiles_dir

    folder = user_profiles_dir()
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in ENDINGS) if folder.is_dir() else []


def _id_in(path: Path) -> str | None:
    """Also of a file that cannot be used."""
    try:
        found = re.search(r"^id:[ \t]*[\"']?([^\s\"'#]+)", path.read_text(encoding="utf-8"), re.MULTILINE)
    except (OSError, ValueError):
        return None
    return None if found is None else found[1]


# ---- boards of the instrument list that have none ------------------------------------------------------------------
@dataclass(frozen=True)
class LeftOut:
    """An instrument of the list that this program does not know: `why`, and the `file` to be corrected, if there is one."""

    ident: str
    model: str
    endpoint: str
    file: Path | None
    why: str


def left_out() -> list[LeftOut]:
    """Those whose description file is gone or cannot be used. (`load_instruments` leaves them out, and only logs it.) If one
    was corrected since, it is known from now on."""
    from ..drivers.loader import REGISTRY, user_profiles_dir
    from ..instruments.registry import entries_of_unknown_models

    entries, found = entries_of_unknown_models(), []
    if not entries:
        return []
    files = {_id_in(path): path for path in _files()}
    for ident, model, endpoint in entries:
        file, why = files.get(model), f"there is no description file for {model!r} in {user_profiles_dir()}"
        if file is not None:
            try:
                _checked(file)
                continue
            except ValueError as exc:
                why = str(exc)
        found.append(LeftOut(ident, model, endpoint, file, why))
    if len(found) < len(entries):
        REGISTRY.reload()
    return found
