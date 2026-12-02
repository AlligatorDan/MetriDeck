"""No test here may see the owner's instrument registry, service or desk config: `LogDefinition`
validation reads the registry, and the desk config names the default log folder. Pointing
`FREESCOPE_DESK_CONFIG` at a file that does not exist is not enough on its own: `DeskConfig.load()`
then falls back to the defaults, which are the owner's real `Documents\\FreeScope` folders - exactly
where a log written without `--out` would land. So the Documents folder is redirected too, as the desk
tests do."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def no_user_registry_or_service(tmp_path_factory, monkeypatch):
    empty = tmp_path_factory.mktemp("freescope-user")
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(empty / "instruments.json"))
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(empty))
    monkeypatch.setenv("FREESCOPE_DESK_CONFIG", str(empty / "freescope.json"))
    from freescope.desk import config

    monkeypatch.setattr(config, "documents_dir", lambda: empty / "Documents")
