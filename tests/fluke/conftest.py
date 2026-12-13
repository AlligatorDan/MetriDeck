"""The `fluke` command group looks in the instrument registry and for a running MetriDeck service. No test here
may see the user's own."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def no_user_registry_or_service(tmp_path_factory, monkeypatch):
    empty = tmp_path_factory.mktemp("metrideck-user")
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(empty / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(empty))
