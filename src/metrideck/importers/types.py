"""Shared types and errors for MetriDeck external capture importers (zero Qt dependencies)."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from ..units import parse_unit
from ..waveform import Capture


class ImportFormatError(ValueError):
    """Raised when an imported capture file cannot be detected or parsed."""


@dataclass(frozen=True)
class ImportedCapture:
    """Result of importing an external oscilloscope waveform file."""

    capture: Capture
    settings: dict[str, str]
    format: str
    source_path: Path
    notes: tuple[str, ...] = ()
    """What was not taken over as it stands in the file, and what had to be guessed. Kept in `settings`, too."""


def with_notes(imported: ImportedCapture, notes: Iterable[str]) -> ImportedCapture:
    """What every import says about itself: its notes, and where the time of the capture is from."""
    kept = tuple(dict.fromkeys(notes))
    settings = {**imported.settings, "Capture time": "the date of the file, not of the measurement"}
    if kept:
        settings["Import notes"] = "; ".join(kept)
    return replace(imported, settings=settings, notes=kept)


def unit_in_file(text: str, name: str, notes: list[str]) -> str:
    """The unit of values that are taken over as they are. One that MetriDeck does not know is kept as it is written."""
    if not text:
        return "V"
    found = parse_unit(text)
    if found is None:
        notes.append(f"the unit {text!r} of {name} is not known: its values are those of the file")
    return found[0] if found is not None and found[1] == 1.0 else text
