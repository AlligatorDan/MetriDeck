"""Shared types and errors for MetriDeck external capture importers (zero Qt dependencies)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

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
