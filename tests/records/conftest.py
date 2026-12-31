"""Saved records in a private home: nothing here reads or writes the user's own folders."""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pytest

from metrideck import config
from metrideck.records.library import Library
from metrideck.waveform import Capture, Trace


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(tmp_path / "metrideck.json"))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "service"))
    monkeypatch.setattr(config, "documents_dir", lambda: tmp_path / "Documents")
    return tmp_path


@pytest.fixture
def library(home):
    return Library(config.DeskConfig().captures_dir)


@pytest.fixture
def logs_dir(home):
    folder = config.DeskConfig().logs_dir
    folder.mkdir(parents=True)
    return folder


def capture_at(hour: int, points: int = 400) -> Capture:
    volts = np.sin(np.arange(points) / 10)
    return Capture({1: Trace(1, volts, 1e6, 1.0, 0.0)}, True, datetime(2026, 12, 1, hour))


def write_log(folder, stem="2026-12-01_080000_Bench log", name="Bench log"):
    """A log as `CsvLogWriter` leaves it: the CSV, its settings and its events."""
    import json

    path = folder / f"{stem}.csv"
    path.write_text("time,elapsed_s,dmm.main [V]\n2026-12-01T08:00:00.000+00:00,0.0,3.3\n", encoding="utf-8")
    path.with_suffix(".json").write_text(
        json.dumps({"format": 1, "name": name, "started": "2026-12-01T08:00:00"}), encoding="utf-8")
    path.with_suffix(".events.jsonl").write_text("", encoding="utf-8")
    return path
