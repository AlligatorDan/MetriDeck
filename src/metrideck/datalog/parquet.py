"""Optional Parquet export for MetriDeck CSV logs (requires `pyarrow`, loaded lazily)."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def _load_pyarrow():
    try:
        import pyarrow as pa
        import pyarrow.csv as pa_csv
        import pyarrow.parquet as pq
    except ImportError as e:
        raise RuntimeError(
            'Parquet export requires pyarrow. Install it with: pip install "metrideck[parquet]"'
        ) from e
    return pa, pa_csv, pq


def parquet_available() -> bool:
    """Return True when the optional `pyarrow` dependency is importable."""
    try:
        _load_pyarrow()
    except RuntimeError:
        return False
    return True


def export_log_parquet(csv_path: str | Path, out_path: str | Path | None = None) -> Path:
    """Convert a MetriDeck log CSV (and its `.json` sidecar if present) to Parquet atomically."""
    _pa, pa_csv, pq = _load_pyarrow()
    csv_file = Path(csv_path)
    if not csv_file.is_file():
        raise FileNotFoundError(f"log CSV not found: {csv_file}")

    target = Path(out_path) if out_path is not None else csv_file.with_suffix(".parquet")
    target.parent.mkdir(parents=True, exist_ok=True)

    # Only an empty cell is no value: "nan", "NA" or "null" in a text column are words.
    options = pa_csv.ConvertOptions(null_values=[""], strings_can_be_null=False)
    table = pa_csv.read_csv(csv_file, convert_options=options)

    sidecar_path = csv_file.with_suffix(".json")
    if sidecar_path.is_file():
        sidecar_text = sidecar_path.read_text(encoding="utf-8")
        sidecar_bytes = json.dumps(json.loads(sidecar_text), ensure_ascii=False).encode("utf-8")
        metadata = dict(table.schema.metadata or {})
        metadata[b"metrideck.sidecar"] = sidecar_bytes
        table = table.replace_schema_metadata(metadata)

    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            pq.write_table(table, fh)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target
