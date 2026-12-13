"""Where the setup backups of `FlukeScopeMeter.set_settings` go, shared by the CLI and the desk worker."""
from __future__ import annotations

from pathlib import Path


def setup_backup_dir(captures_dir: Path, ident: str) -> Path:
    """`<captures_dir>/setup-backups/<instrument id>`: the desk config's captures folder, under the
    instrument id the backup is named by - the registry's id, so the CLI's `-i` name, the simulated
    meter's own id and `<model id>-<port>` of a directly opened meter all land in one folder each."""
    return Path(captures_dir) / "setup-backups" / ident