"""Pluggable capture storage backends (`npz`, `parquet`, `hdf5`) with zero Qt dependencies.

- Default (`npz`): unchanged NumPy compressed archive for captures `<= 1_000_000` points/channel.
- Parquet (`[parquet]`, `pyarrow`): columnar ZSTD-compressed arrays with 250k-row groups and
  slice-on-read (`start`/`stop`) that only decodes overlapping row groups.
- HDF5 (`[hdf5]`, `h5py`): chunked datasets `/traces/ch{n}/volts` with gzip compression and HDF5
  attributes, supporting slice-on-read directly from chunked datasets without loading the full file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..waveform import Capture, Trace

STORAGE_FORMATS: tuple[str, ...] = ("npz", "parquet", "hdf5")
AUTO_THRESHOLD_POINTS: int = 1_000_000
PARQUET_ROW_GROUP_SIZE: int = 250_000
HDF5_CHUNK_SIZE: int = 262_144
TMP_PREFIX: str = ".capture-tmp-"

_EXT_BY_FORMAT: dict[str, str] = {
    "npz": ".npz",
    "parquet": ".parquet",
    "hdf5": ".h5",
}
_FORMAT_BY_EXT: dict[str, str] = {
    ".npz": "npz",
    ".parquet": "parquet",
    ".pq": "parquet",
    ".h5": "hdf5",
    ".hdf5": "hdf5",
}
CAPTURE_SUFFIXES: tuple[str, ...] = (".npz", ".parquet", ".pq", ".h5", ".hdf5")
_META_KEY = b"metrideck_capture"


def has_parquet() -> bool:
    """True when `pyarrow` is importable in the current Python environment."""
    return importlib.util.find_spec("pyarrow") is not None


def has_hdf5() -> bool:
    """True when `h5py` is importable in the current Python environment."""
    return importlib.util.find_spec("h5py") is not None


def available_formats() -> tuple[str, ...]:
    """Return all storage formats usable in this environment."""
    out = ["npz"]
    if has_parquet():
        out.append("parquet")
    if has_hdf5():
        out.append("hdf5")
    return tuple(out)


def format_extension(fmt: str) -> str:
    key = str(fmt or "").strip().lower()
    if key not in _EXT_BY_FORMAT:
        raise ValueError(f"unsupported storage format {fmt!r}; choose from {', '.join(STORAGE_FORMATS)}")
    return _EXT_BY_FORMAT[key]


def detect_storage_format(path: str | Path) -> str:
    """Infer capture storage format from file suffix (defaults to `'npz'`)."""
    ext = Path(path).suffix.lower()
    return _FORMAT_BY_EXT.get(ext, "npz")


def resolve_storage_format(
    requested: str = "auto",
    points: int = 0,
    *,
    threshold: int = AUTO_THRESHOLD_POINTS,
    equal_lengths: bool = True,
    path_hint: str | Path | None = None,
) -> tuple[str, str | None]:
    """Resolve `'auto' | 'npz' | 'parquet' | 'hdf5'` into `(actual_format, notice)`.

    - `'auto'`: honors an explicit `.parquet`/`.pq`/`.h5`/`.hdf5` suffix on `path_hint` (L1);
      otherwise uses `'npz'` when `points <= threshold`; for larger captures prefers `'parquet'`
      (only when all channel lengths are equal, M1), then `'hdf5'`, and falls back gracefully to
      `'npz'` with an actionable notice if unavailable.
    - Explicit `'parquet'` / `'hdf5'`: raises `ImportError` with install hint if missing.
    """
    req = str(requested or "auto").strip().lower()
    if req == "h5":
        req = "hdf5"
    if req == "auto" and path_hint is not None:
        ext = Path(path_hint).suffix.lower()
        if ext in (".parquet", ".pq"):
            req = "parquet"
        elif ext in (".h5", ".hdf5"):
            req = "hdf5"
    if req == "auto":
        if int(points) <= int(threshold):
            return "npz", None
        if equal_lengths and has_parquet():
            return "parquet", None
        if has_hdf5():
            return "hdf5", None
        if not equal_lengths and has_parquet():
            return (
                "npz",
                "channel lengths differ (Parquet requires equal lengths) and h5py is not installed; "
                "falling back to .npz",
            )
        return (
            "npz",
            f"capture has {int(points):,} points (> {int(threshold):,}), but neither pyarrow nor h5py is installed; "
            "falling back to .npz (install with `pip install metrideck[parquet]` or `metrideck[hdf5]`)",
        )
    if req == "npz":
        return "npz", None
    if req == "parquet":
        if not has_parquet():
            raise ImportError(
                "Parquet storage requires pyarrow. Install it with: pip install metrideck[parquet]"
            )
        return "parquet", None
    if req == "hdf5":
        if not has_hdf5():
            raise ImportError(
                "HDF5 storage requires h5py. Install it with: pip install metrideck[hdf5]"
            )
        return "hdf5", None
    raise ValueError(f"unsupported storage format {requested!r}; choose from auto, npz, parquet, hdf5")


def _normalize_slice(length: int, start: int | None, stop: int | None) -> tuple[int, int]:
    if (start is not None and int(start) < 0) or (stop is not None and int(stop) < 0):
        raise ValueError(f"start and stop are sample numbers from the beginning, not {start}..{stop}")
    s = 0 if start is None else int(start)
    e = length if stop is None else min(length, int(stop))
    if e < s:
        e = s
    return s, e


def _capture_metadata_dict(cap: Capture) -> dict[str, Any]:
    channels_meta: dict[str, dict[str, Any]] = {}
    for ch, tr in sorted(cap.traces.items()):
        channels_meta[str(ch)] = {
            "srate": float(tr.srate),
            "vdiv": float(tr.vdiv),
            "offset": float(tr.offset),
            "trigger_index": int(tr.trigger_index),
            "sample_resolution": None if tr.sample_resolution is None else float(tr.sample_resolution),
            "unit": str(tr.unit),
            "rails": None if tr.rails is None else [float(v) for v in tr.rails],
            "has_envelope": tr.envelope is not None,
            "length": int(len(tr.volts)),
        }
    return {
        "version": 1,
        "triggered": bool(cap.triggered),
        "timestamp": cap.timestamp.isoformat(),
        "fresh": cap.fresh,
        "channels": sorted(int(ch) for ch in cap.traces),
        "channel_meta": channels_meta,
    }


def _build_trace_from_meta(
    ch: int,
    volts: np.ndarray,
    meta: dict[str, Any],
    *,
    slice_start: int = 0,
    envelope: tuple[np.ndarray, np.ndarray] | None = None,
) -> Trace:
    orig_trig = meta.get("trigger_index")
    trig_val = None if orig_trig is None else int(orig_trig) - int(slice_start)
    # Match Capture.load() convention: if un-sliced and trigger is dead center, keep trigger_offset=None
    if slice_start == 0 and trig_val == len(volts) // 2:
        trig_val = None
    res_raw = meta.get("sample_resolution")
    return Trace(
        channel=int(ch),
        volts=np.asarray(volts),
        srate=float(meta["srate"]),
        vdiv=float(meta["vdiv"]),
        offset=float(meta["offset"]),
        trigger_offset=trig_val,
        sample_resolution=None if res_raw is None else float(res_raw),
        unit="V" if meta.get("unit") is None else str(meta["unit"]),       # "" is a dimensionless trace
        envelope=envelope,
        rails=None if meta.get("rails") is None else (float(meta["rails"][0]), float(meta["rails"][1])),
    )


# ---- Parquet backend -----------------------------------------------------------------------------

def _save_parquet(cap: Capture, path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    meta = _capture_metadata_dict(cap)
    columns: dict[str, Any] = {}
    chans = sorted(cap.traces)
    if chans:
        n_rows = len(cap.traces[chans[0]].volts)
        for ch in chans:
            tr = cap.traces[ch]
            if len(tr.volts) != n_rows:
                raise ValueError(
                    f"Parquet capture requires equal channel lengths (CH{chans[0]}={n_rows}, CH{ch}={len(tr.volts)})"
                )
            columns[f"ch{ch}_volts"] = pa.array(np.ascontiguousarray(tr.volts))
            if tr.envelope is not None:
                columns[f"ch{ch}_env_min"] = pa.array(np.ascontiguousarray(tr.envelope[0]))
                columns[f"ch{ch}_env_max"] = pa.array(np.ascontiguousarray(tr.envelope[1]))
    else:
        columns["empty"] = pa.array([], type=pa.float64())

    table = pa.table(columns)
    existing_meta = dict(table.schema.metadata or {})
    existing_meta[_META_KEY] = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    table = table.replace_schema_metadata(existing_meta)
    pq.write_table(
        table,
        path,
        compression="zstd",
        row_group_size=PARQUET_ROW_GROUP_SIZE,
    )


def _load_parquet(
    path: Path,
    *,
    start: int | None = None,
    stop: int | None = None,
) -> Capture:
    import pyarrow as pa
    import pyarrow.parquet as pq

    with pq.ParquetFile(path) as pf:
        schema_meta = pf.schema_arrow.metadata or {}
        raw_meta = schema_meta.get(_META_KEY)
        if raw_meta is None:
            raise ValueError(f"{path.name} is missing MetriDeck capture metadata ({_META_KEY.decode()})")
        meta = json.loads(raw_meta.decode("utf-8"))
        ver = meta.get("version", 1)
        if ver != 1:
            raise ValueError(f"{path.name}: unsupported MetriDeck Parquet capture version {ver!r}")
        total_rows = int(pf.metadata.num_rows)
        s, e = _normalize_slice(total_rows, start, stop)

        if total_rows == 0 or s >= e:
            table = pf.schema_arrow.empty_table()
            slice_start = s
        elif s == 0 and e == total_rows:
            table = pf.read()
            slice_start = 0
        else:
            # Read ONLY the row groups overlapping [s, e)
            needed_rgs: list[int] = []
            rg_offset = 0
            first_rg_start = 0
            for rg_idx in range(pf.num_row_groups):
                rg_rows = pf.metadata.row_group(rg_idx).num_rows
                rg_end = rg_offset + rg_rows
                if rg_end > s and rg_offset < e:
                    if not needed_rgs:
                        first_rg_start = rg_offset
                    needed_rgs.append(rg_idx)
                rg_offset = rg_end
                if rg_offset >= e:
                    break
            if needed_rgs:
                raw_tbl = pf.read_row_groups(needed_rgs)
                local_start = s - first_rg_start
                table = raw_tbl.slice(local_start, e - s)
            else:
                table = pf.schema_arrow.empty_table()
            slice_start = s

    traces: dict[int, Trace] = {}
    ch_meta_map = meta.get("channel_meta") or {}
    for ch in meta.get("channels", []):
        ch_int = int(ch)
        cm = ch_meta_map[str(ch_int)]
        col_name = f"ch{ch_int}_volts"
        wanted = [col_name] + ([f"ch{ch_int}_env_min", f"ch{ch_int}_env_max"] if cm.get("has_envelope") else [])
        if missing := [name for name in wanted if name not in table.column_names]:
            raise ValueError(f"{path.name}: channel {ch_int} lacks {', '.join(missing)}: the file is damaged")
        volts = table.column(col_name).to_numpy(zero_copy_only=False)
        env = None
        if cm.get("has_envelope"):
            env = (
                table.column(f"ch{ch_int}_env_min").to_numpy(zero_copy_only=False),
                table.column(f"ch{ch_int}_env_max").to_numpy(zero_copy_only=False),
            )
        traces[ch_int] = _build_trace_from_meta(ch_int, volts, cm, slice_start=slice_start, envelope=env)

    fresh = meta.get("fresh")
    if fresh is not None and not isinstance(fresh, bool):
        raise ValueError("capture freshness must be a boolean")
    return Capture(
        traces=traces,
        triggered=bool(meta.get("triggered", True)),
        timestamp=datetime.fromisoformat(str(meta["timestamp"])),
        fresh=fresh,
    )


# ---- HDF5 backend --------------------------------------------------------------------------------

def _save_hdf5(cap: Capture, path: Path) -> None:
    import h5py

    meta = _capture_metadata_dict(cap)
    with h5py.File(path, "w") as fh:
        fh.attrs["metrideck_version"] = 1
        fh.attrs["triggered"] = bool(cap.triggered)
        fh.attrs["timestamp"] = cap.timestamp.isoformat()
        if cap.fresh is not None:
            fh.attrs["fresh"] = bool(cap.fresh)
        fh.attrs["channels"] = np.array(sorted(cap.traces), dtype=np.int64)
        traces_grp = fh.create_group("traces")
        for ch, tr in sorted(cap.traces.items()):
            grp = traces_grp.create_group(f"ch{ch}")
            n = len(tr.volts)
            chunks = (min(HDF5_CHUNK_SIZE, max(1, n)),) if n > 0 else None
            kwargs: dict[str, Any] = {}
            if chunks is not None:
                kwargs["chunks"] = chunks
                kwargs["compression"] = "gzip"
                kwargs["compression_opts"] = 1
            grp.create_dataset("volts", data=np.ascontiguousarray(tr.volts), **kwargs)
            if tr.envelope is not None:
                grp.create_dataset("env_min", data=np.ascontiguousarray(tr.envelope[0]), **kwargs)
                grp.create_dataset("env_max", data=np.ascontiguousarray(tr.envelope[1]), **kwargs)
            cm = meta["channel_meta"][str(ch)]
            grp.attrs["srate"] = cm["srate"]
            grp.attrs["vdiv"] = cm["vdiv"]
            grp.attrs["offset"] = cm["offset"]
            grp.attrs["trigger_index"] = cm["trigger_index"]
            if cm["sample_resolution"] is not None:
                grp.attrs["sample_resolution"] = cm["sample_resolution"]
            grp.attrs["unit"] = cm["unit"]
            if cm["rails"] is not None:
                grp.attrs["rails"] = np.array(cm["rails"], dtype=float)


def _load_hdf5(
    path: Path,
    *,
    start: int | None = None,
    stop: int | None = None,
) -> Capture:
    import h5py

    with h5py.File(path, "r") as fh:
        if "traces" not in fh:
            raise ValueError(f"{path.name} is missing '/traces' group")
        raw_ch = fh.attrs.get("channels")
        chans = [int(c) for c in np.asarray(raw_ch).tolist()] if raw_ch is not None else []
        traces_grp = fh["traces"]
        traces: dict[int, Trace] = {}
        for ch in chans:
            grp = traces_grp[f"ch{ch}"]
            ds = grp["volts"]
            total = int(ds.shape[0])
            s, e = _normalize_slice(total, start, stop)
            volts = np.asarray(ds[s:e])
            env = None
            if "env_min" in grp and "env_max" in grp:
                env = (np.asarray(grp["env_min"][s:e]), np.asarray(grp["env_max"][s:e]))
            elif ("env_min" in grp) != ("env_max" in grp):
                raise ValueError(f"channel {ch} has only half of its min/max envelope in {path.name}")
            cm = {
                "srate": float(grp.attrs["srate"]),
                "vdiv": float(grp.attrs["vdiv"]),
                "offset": float(grp.attrs["offset"]),
                "trigger_index": int(grp.attrs["trigger_index"]) if "trigger_index" in grp.attrs else total // 2,
                "sample_resolution": float(grp.attrs["sample_resolution"]) if "sample_resolution" in grp.attrs else None,
                "unit": str(grp.attrs.get("unit", "V")),
                "rails": grp.attrs["rails"] if "rails" in grp.attrs else None,
            }
            traces[ch] = _build_trace_from_meta(ch, volts, cm, slice_start=s, envelope=env)

        raw_fresh = fh.attrs.get("fresh")
        if raw_fresh is None:
            fresh = None
        else:
            fresh_val = raw_fresh.item() if hasattr(raw_fresh, "item") else raw_fresh
            if not isinstance(fresh_val, bool):
                raise ValueError("capture freshness must be a boolean")
            fresh = fresh_val
        raw_trig = fh.attrs.get("triggered", True)
        triggered = bool(raw_trig.item() if hasattr(raw_trig, "item") else raw_trig)
        ts = datetime.fromisoformat(str(fh.attrs["timestamp"]))
        return Capture(traces=traces, triggered=triggered, timestamp=ts, fresh=fresh)


# ---- Public unified save / load / metadata inspect dispatch --------------------------------------

def inspect_capture_metadata(path: str | Path, *, fmt: str | None = None) -> tuple[datetime, int, list[int]]:
    """Read `(timestamp, points, channels)` from file headers without loading full sample arrays (L6)."""
    p = Path(path)
    actual = detect_storage_format(p) if not fmt else str(fmt).strip().lower()
    if actual == "h5":
        actual = "hdf5"
    if actual == "parquet":
        if not has_parquet():
            raise ImportError(f"Cannot inspect Parquet capture {p.name}: pyarrow is not installed")
        import pyarrow.parquet as pq

        with pq.ParquetFile(p) as pf:
            raw_meta = (pf.schema_arrow.metadata or {}).get(_META_KEY)
            if raw_meta is None:
                raise ValueError(f"{p.name} is missing MetriDeck capture metadata")
            meta = json.loads(raw_meta.decode("utf-8"))
            if meta.get("version", 1) != 1:
                raise ValueError(f"{p.name}: unsupported MetriDeck Parquet capture version {meta.get('version')!r}")
            chans = sorted(int(c) for c in meta.get("channels", []))
            pts = int(pf.metadata.num_rows) if chans else 0
            ts = datetime.fromisoformat(str(meta["timestamp"]))
            return ts, pts, chans
    if actual == "hdf5":
        if not has_hdf5():
            raise ImportError(f"Cannot inspect HDF5 capture {p.name}: h5py is not installed")
        import h5py

        with h5py.File(p, "r") as fh:
            if "traces" not in fh:
                raise ValueError(f"{p.name} is missing '/traces' group")
            raw_ch = fh.attrs.get("channels")
            chans = sorted(int(c) for c in np.asarray(raw_ch).tolist()) if raw_ch is not None else []
            pts = int(fh["traces"][f"ch{chans[0]}"]["volts"].shape[0]) if chans else 0
            ts = datetime.fromisoformat(str(fh.attrs["timestamp"]))
            return ts, pts, chans
    cap = Capture.load(p)
    return cap.timestamp, cap.points, sorted(cap.traces)


def _write_atomic(cap: Capture, target: Path, fmt: str) -> None:
    ext = format_extension(fmt)
    tmp = target.with_name(f"{TMP_PREFIX}{uuid.uuid4().hex}{ext}")
    try:
        if fmt == "npz":
            cap.save(tmp)
        elif fmt == "parquet":
            _save_parquet(cap, tmp)
        elif fmt == "hdf5":
            _save_hdf5(cap, tmp)
        else:
            raise ValueError(f"unsupported storage format {fmt!r}")
        delay = 0.02
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 4:
                    raise
            import time
            time.sleep(delay)
            delay *= 2
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_capture_data(
    cap: Capture,
    path: str | Path,
    *,
    fmt: str = "auto",
    threshold: int = AUTO_THRESHOLD_POINTS,
) -> tuple[Path, str, str | None]:
    """Save `cap` atomically in `fmt` (`'auto' | 'npz' | 'parquet' | 'hdf5'`).

    Returns `(saved_path, actual_format, notice)`. When `fmt='auto'`, honors an explicit
    `.parquet`/`.h5` suffix on `path`, otherwise sets the extension to match the resolved format.
    """
    target = Path(path)
    equal_lengths = len({len(tr.volts) for tr in cap.traces.values()}) <= 1
    actual, notice = resolve_storage_format(
        fmt,
        cap.points,
        threshold=threshold,
        equal_lengths=equal_lengths,
        path_hint=target,
    )
    want_ext = format_extension(actual)
    if target.suffix.lower() != want_ext:
        if target.suffix.lower() in _FORMAT_BY_EXT or not target.suffix:
            target = target.with_suffix(want_ext)
        else:
            target = target.with_name(target.name + want_ext)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(cap, target, actual)
    return target, actual, notice


def load_capture_data(
    path: str | Path,
    *,
    fmt: str | None = None,
    start: int | None = None,
    stop: int | None = None,
) -> Capture:
    """Load a `Capture` from `.npz`, `.parquet`, or `.h5` (with optional slice-on-read `[start:stop]`)."""
    p = Path(path)
    actual = detect_storage_format(p) if not fmt else str(fmt).strip().lower()
    if actual == "h5":
        actual = "hdf5"
    if actual == "npz":
        cap = Capture.load(p)
        if start is None and stop is None:
            return cap
        sliced: dict[int, Trace] = {}
        for ch, tr in cap.traces.items():
            s, e = _normalize_slice(len(tr.volts), start, stop)
            env = None if tr.envelope is None else (tr.envelope[0][s:e], tr.envelope[1][s:e])
            sliced[ch] = Trace(
                channel=ch,
                volts=tr.volts[s:e],
                srate=tr.srate,
                vdiv=tr.vdiv,
                offset=tr.offset,
                trigger_offset=tr.trigger_index - s,
                sample_resolution=tr.sample_resolution,
                unit=tr.unit,
                envelope=env,
                rails=tr.rails,
            )
        return Capture(traces=sliced, triggered=cap.triggered, timestamp=cap.timestamp, fresh=cap.fresh)
    if actual == "parquet":
        if not has_parquet():
            raise ImportError(
                f"Cannot load Parquet capture {p.name}: pyarrow is not installed "
                "(install with `pip install metrideck[parquet]`)"
            )
        return _load_parquet(p, start=start, stop=stop)
    if actual == "hdf5":
        if not has_hdf5():
            raise ImportError(
                f"Cannot load HDF5 capture {p.name}: h5py is not installed "
                "(install with `pip install metrideck[hdf5]`)"
            )
        return _load_hdf5(p, start=start, stop=stop)
    raise ValueError(f"unsupported storage format {actual!r}")


class CaptureStore:
    """Thin facade for pluggable MetriDeck capture storage (`npz`, `parquet`, `hdf5`)."""

    def __init__(self, *, default_format: str = "auto", threshold: int = AUTO_THRESHOLD_POINTS) -> None:
        self.default_format = default_format
        self.threshold = int(threshold)

    @staticmethod
    def available_formats() -> tuple[str, ...]:
        return available_formats()

    def resolve_format(self, requested: str | None = None, *, points: int = 0) -> tuple[str, str | None]:
        return resolve_storage_format(requested or self.default_format, points, threshold=self.threshold)

    def save(self, cap: Capture, path: str | Path, *, fmt: str | None = None) -> tuple[Path, str, str | None]:
        return save_capture_data(cap, path, fmt=fmt or self.default_format, threshold=self.threshold)

    @staticmethod
    def load(
        path: str | Path,
        *,
        fmt: str | None = None,
        start: int | None = None,
        stop: int | None = None,
    ) -> Capture:
        return load_capture_data(path, fmt=fmt, start=start, stop=stop)
