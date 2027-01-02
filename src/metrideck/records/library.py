"""The capture library: one .npz per capture plus a .json sidecar with name, notes, settings, analyses."""
from __future__ import annotations

import contextlib
import copy
import csv
import hashlib
import json
import os
import re
import threading
import time
import uuid
from typing import TYPE_CHECKING, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..storage import (
    CAPTURE_SUFFIXES,
    TMP_PREFIX,
    detect_storage_format,
    format_extension,
    inspect_capture_metadata,
    load_capture_data,
    resolve_storage_format,
    save_capture_data,
)
from ..waveform import Capture
from . import trash
from .._record_lock import record_lock
from ..config import atomic_write_text
from .math_channels import parse_defs, to_json

if TYPE_CHECKING:
    from ..instruments.openlcr.workflows import BatchResult, SweepResult

READ_TRIES, READ_DELAY = 5, 0.1
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# one Capture all (a Capture across every instrument): its folder, and what an id of one may look like
GROUPS_DIR = "groups"
LCR_SWEEPS_DIR = "lcr_sweeps"
LCR_BATCHES_DIR = "lcr_batches"
SCREENSHOTS_DIR = "screenshots"
SWEEP_SUFFIX = ".lcr-sweep.json"
BATCH_SUFFIX = ".lcr-batch.json"
_GROUP_ID = re.compile(r"[0-9a-fA-F]{8,64}\Z")
# a log's own group id: the stem `datalog.writer.reserve_stem` claims for a log's three files - the instant
# it started, then its name (never empty), then "_2", "_3", ... when that name was already taken
_LOG_STEM = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_.+\Z")


FINGERPRINT_BYTES = 64 * 1024


def _read_head(npz: Path) -> tuple[int, bytes]:
    """The size of the file and its first FINGERPRINT_BYTES (the one read a fingerprint costs)."""
    with open(npz, "rb") as f:
        head = f.read(FINGERPRINT_BYTES)
        size = os.fstat(f.fileno()).st_size
    return size, head


def capture_fingerprint(npz: Path, created: datetime) -> str | None:
    """A capture's identity: "<file size>|<captured_at>|<SHA-256 of the first 64 KiB>". The .npz is written
    once, atomically, and a rename only moves it, so the fingerprint follows the capture; a different capture
    with the same name or the same instant differs in size or content. One 64 KiB read, never the whole file.
    None when the file cannot be read."""
    try:
        size, head = _read_head(npz)
    except OSError:
        return None
    return f"{size}|{created.isoformat()}|{hashlib.sha256(head).hexdigest()}"


def _normalize_manifest(data: object) -> dict | None:
    """Normalise optional manifest fields when read; ignore malformed warnings without dropping valid fields."""
    if not isinstance(data, dict):
        return None
    out = dict(data)
    if "started" in out and out["started"] is not None:
        out["started"] = str(out["started"])
    for key in ("captured", "skipped"):
        if key in out:
            val = out[key]
            out[key] = {str(k): str(v) for k, v in val.items()} if isinstance(val, dict) else {}
    if "captured_fp" in out:                                  # a null stays null: identity unknown, not a name
        val = out["captured_fp"]
        out["captured_fp"] = ({str(k): (None if v is None else str(v)) for k, v in val.items()}
                              if isinstance(val, dict) else {})
    if "warnings" in out:
        val = out["warnings"]
        if isinstance(val, dict):
            out["warnings"] = {str(k): str(v) for k, v in val.items()}
        else:
            out.pop("warnings", None)
    if "instruments" in out:
        inst = out["instruments"]
        out["instruments"] = [str(x) for x in inst] if isinstance(inst, list) else []
    return out


def is_log_group(group: dict | None) -> bool:
    """A group that is a log's, not a Capture all's: a log groups the waveforms it saved under its own
    file stem ("2026-11-18_093015_Bench log"), which is never the hex id a bench run is named by. A log
    writes no manifest of its own, so this is how the Library knows what such a row came from.

    It takes an id of that shape to say so: a capture whose group is missing, empty or damaged belongs to
    no log, and neither does one whose group names something nobody wrote. The shape is the log writer's
    own (`datalog.writer.reserve_stem`, which `TrendPlot` uses too): the instant the log started, then its
    name, then "_2", "_3", ... if that name was taken. A bench run's hex id is asked about first and stays
    a bench run's, which is what the manifest lookup beside it depends on."""
    if group is None or "run" in group:                 # (a test run's folder is named the same way)
        return False
    ident = group.get("id")
    if not isinstance(ident, str) or not ident.strip():
        return False
    if _GROUP_ID.match(ident):
        return False                                    # a bench run's id, whatever else it looks like
    return _LOG_STEM.match(ident) is not None


def group_mark(group: dict | None) -> str:
    """A capture's Capture all in a few words: the instant the run started ("" if it belongs to no run).
    The full outcome of the run is its manifest, not this."""
    if group is None:
        return ""
    if "run" in group:
        return f"Test run {group.get('id')}"
    if is_log_group(group):
        return f"Log {group['id']}"
    started = str(group.get("started") or "")
    return f"Capture all {started[11:16]}" if len(started) >= 16 else "Capture all"


def display_group(rec: CaptureRecord) -> dict | None:
    """The group a row shows: the stored one, else the display hint inferred by the listing. Never used to
    select a whole group - that is `rec.group` alone."""
    group = getattr(rec, "group", None)
    return group if group is not None else getattr(rec, "hint_group", None)


# Windows device names: "CON", "con.txt", "COM1.npz" ... open the device, never a file
RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"}
                           | {f"{p}{d}" for p in ("COM", "LPT") for d in "123456789¹²³"})


def safe_name(name: str) -> str:
    s = _BAD.sub("_", name)
    s = re.sub(r"\s+", " ", s).strip()
    s = s[:80].rstrip(". ") or "capture"
    base, dot, rest = s.partition(".")
    if base.rstrip(" ").upper() in RESERVED_NAMES:
        s = base.rstrip(" ") + "_" + dot + rest
    return s


@dataclass
class CaptureRecord:
    npz: Path
    name: str
    notes: str
    created: datetime
    points: int
    channels: list[int]
    settings: dict[str, str]
    client: str
    analyses: list[dict] = field(default_factory=list)
    error: str | None = None
    group: dict | None = None    # whose this capture is part of: a Capture all's {"id", "started",
                                 # "instruments"}, or a log's - the same shape, plus "log": the CSV that log
                                 # was written to, wherever `--out` or `logs_dir` put it
    # A Capture all this bare .npz looks like it belongs to, inferred by the listing from a manifest.
    # Display only: never stored in the sidecar and never used to select a whole group (Report).
    hint_group: dict | None = field(default=None, repr=False, compare=False)
    warning: str | None = None
    damaged: str = ""            # the sidecar is there, but cannot be read: what it said is not in this record
    math: list[dict] = field(default_factory=list)   # the math-channel definitions, raw JSON form
    storage_format: str = "npz"                      # "npz" | "parquet" | "hdf5"
    _file_version: tuple[int, int, int, int] | None = field(default=None, repr=False, compare=False)
    # (mtime_ns, size) of the sidecar as it was when this record's sidecar data was read; None when
    # the record was read from the .npz alone - no proof of what the sidecar holds (math F1)
    _sidecar_version: tuple[int, int] | None = field(default=None, repr=False, compare=False)

    @property
    def data_file(self) -> Path:
        return self.npz

    @property
    def sidecar(self) -> Path:
        return self.npz.with_suffix(".json")

    @property
    def created_label(self) -> str:
        return self.created.isoformat(sep=" ", timespec="seconds")

    @property
    def created_epoch_seconds(self) -> float:
        """Sortable instant, interpreting a legacy naive datetime in the system's local timezone."""
        try:
            return self.created.timestamp()
        except (OSError, OverflowError, ValueError):
            # Windows cannot convert some legacy dates outside its local timestamp range.
            return self.created.replace(tzinfo=timezone.utc).timestamp()

    def load_capture(self, *, start: int | None = None, stop: int | None = None) -> Capture:
        return load_capture_data(self.npz, fmt=self.storage_format, start=start, stop=stop)


def _parse_iso_datetime(value: str | None, fallback_path: Path) -> datetime:
    if value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(fallback_path.stat().st_mtime)
    except OSError:
        return datetime.fromtimestamp(0)


def _local_label(dt: datetime) -> str:
    """Date and time of this computer, as captures have them: LCR files hold UTC."""
    if dt.tzinfo is not None:
        try:
            dt = dt.astimezone().replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            pass
    return dt.isoformat(sep=" ", timespec="seconds")


def _epoch_seconds(dt: datetime) -> float:
    try:
        return dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return dt.replace(tzinfo=timezone.utc).timestamp()


@dataclass
class LcrSweepRecord:
    """One saved OpenLCR frequency sweep in `<captures_dir>/lcr_sweeps/`."""

    path: Path
    name: str
    notes: str
    created: datetime
    instrument: str
    points: int
    func: str
    sec: str
    group: dict | None = None
    error: str = ""                 # why the file cannot be read

    @property
    def csv_path(self) -> Path:
        base = self.path.name[:-len(SWEEP_SUFFIX)] if self.path.name.endswith(SWEEP_SUFFIX) else self.path.stem
        return self.path.with_name(f"{base}.csv")

    @property
    def created_label(self) -> str:
        return _local_label(self.created)

    @property
    def created_epoch_seconds(self) -> float:
        return _epoch_seconds(self.created)

    def load(self) -> SweepResult:
        from ..instruments.openlcr.workflows import SweepResult

        data = json.loads(self.path.read_text(encoding="utf-8"))
        return SweepResult.from_dict(data["sweep"])


@dataclass
class LcrBatchRecord:
    """One saved OpenLCR component batch in `<captures_dir>/lcr_batches/`."""

    path: Path
    name: str
    notes: str
    created: datetime
    instrument: str
    total: int
    pass_count: int
    fail_count: int
    open_count: int
    group: dict | None = None
    error: str = ""                 # why the file cannot be read

    @property
    def csv_path(self) -> Path:
        base = self.path.name[:-len(BATCH_SUFFIX)] if self.path.name.endswith(BATCH_SUFFIX) else self.path.stem
        return self.path.with_name(f"{base}.csv")

    @property
    def created_label(self) -> str:
        return _local_label(self.created)

    @property
    def created_epoch_seconds(self) -> float:
        return _epoch_seconds(self.created)

    def load(self) -> BatchResult:
        from ..instruments.openlcr.workflows import BatchResult

        data = json.loads(self.path.read_text(encoding="utf-8"))
        return BatchResult.from_dict(data["batch"])


def sweep_record(path: Path) -> LcrSweepRecord:
    """The sweep in a file; one that cannot be read has an `error`. FileNotFoundError: it is gone."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sweep = data["sweep"]
        return LcrSweepRecord(
            path=path,
            name=str(data.get("name") or path.stem),
            notes=str(data.get("notes", "")),
            created=_parse_iso_datetime(data.get("created") or sweep.get("started"), path),
            instrument=str(data.get("instrument") or "openlcr"),
            points=len(sweep.get("points") or ()),
            func=str(sweep.get("func") or "AUTO"),
            sec=str(sweep.get("sec") or "AUTO"),
            group=dict(data["group"]) if isinstance(data.get("group"), dict) else None,
        )
    except FileNotFoundError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return LcrSweepRecord(path, path.name, "", _parse_iso_datetime(None, path), "openlcr", 0, "", "",
                              error=f"cannot be read: {type(exc).__name__}: {exc}")


def batch_record(path: Path) -> LcrBatchRecord:
    """The batch in a file; one that cannot be read has an `error`. FileNotFoundError: it is gone."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        batch = data["batch"]
        rows = batch.get("rows") or ()
        verdicts = [r.get("verdict") for r in rows if isinstance(r, dict)]
        return LcrBatchRecord(
            path=path,
            name=str(data.get("name") or path.stem),
            notes=str(data.get("notes", "")),
            created=_parse_iso_datetime(data.get("created") or batch.get("started"), path),
            instrument=str(data.get("instrument") or "openlcr"),
            total=len(rows),
            pass_count=verdicts.count("PASS"),
            fail_count=verdicts.count("FAIL"),
            open_count=verdicts.count("OPEN"),
            group=dict(data["group"]) if isinstance(data.get("group"), dict) else None,
        )
    except FileNotFoundError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return LcrBatchRecord(path, path.name, "", _parse_iso_datetime(None, path), "openlcr", 0, 0, 0, 0,
                              error=f"cannot be read: {type(exc).__name__}: {exc}")


def _write_csv_rows_atomic(path: Path, rows: list[list]) -> None:
    import io
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    atomic_write_text(path, buf.getvalue())


def _reserve_unique_stem(folder: Path, stem: str, suffix: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        candidate = folder / (f"{stem}{suffix}" if n == 1 else f"{stem}_{n}{suffix}")
        try:
            with open(candidate, "xb"):
                return candidate
        except FileExistsError:
            n += 1


def _same_run(a: dict, b: dict) -> bool:
    """Same tool, channel and parameters (entries without a tool are never treated as the same run)."""
    if a.get("tool") is None or b.get("tool") is None:
        return a is b
    return (a.get("tool"), a.get("channel"), a.get("params") or {}) == (b.get("tool"), b.get("channel"),
                                                                        b.get("params") or {})


def _write_sidecar(rec: CaptureRecord) -> None:
    data = {"name": rec.name, "notes": rec.notes, "created": rec.created.isoformat(), "points": rec.points,
            "channels": rec.channels, "settings": rec.settings, "client": rec.client, "analyses": rec.analyses}
    if rec.group is not None:
        data["group"] = rec.group
    if rec.math:
        data["math"] = rec.math
    if rec.storage_format and rec.storage_format != "npz":
        data["storage_format"] = rec.storage_format
        data["data_file"] = rec.npz.name
    atomic_write_text(rec.sidecar, json.dumps(data, indent=2))


def _from_npz(npz: Path) -> CaptureRecord:
    fmt = detect_storage_format(npz)
    try:
        created, pts, chans = inspect_capture_metadata(npz, fmt=fmt)
        return CaptureRecord(
            npz, npz.stem, "", created, pts, chans, {}, "", [], storage_format=fmt
        )
    except Exception as e:      # corrupt, truncated, missing optional backend...
        try:
            created = datetime.fromtimestamp(npz.stat().st_mtime)
        except OSError:
            created = datetime.fromtimestamp(0)
        return CaptureRecord(
            npz, npz.stem, "", created, 0, [], {}, "", [], error=f"{type(e).__name__}: {e}", storage_format=fmt
        )


def _sidecar_matches_file(d: dict, npz: Path) -> bool:
    """Return True if sidecar dict `d` belongs to `npz` (L-1: legacy sidecars without data_file belong only to .npz)."""
    data_file = d.get("data_file")
    if isinstance(data_file, str) and data_file.strip():
        return data_file.strip() == npz.name
    return npz.suffix.lower() == ".npz"


def _sidecar_belongs_to(sidecar: Path, npz: Path) -> bool:
    """Return True when `sidecar` on disk belongs to `npz` (safe to delete alongside `npz`)."""
    try:
        d = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return npz.suffix.lower() == ".npz"
    if not isinstance(d, dict):
        return npz.suffix.lower() == ".npz"
    return _sidecar_matches_file(d, npz)


class _OfAnotherCapture(ValueError):
    """The sidecar of that name belongs to a data file with another suffix."""


def _parse_sidecar(npz: Path, raw: bytes) -> CaptureRecord:
    d = json.loads(raw.decode("utf-8"))
    if not isinstance(d, dict):
        raise ValueError("it is not a JSON object")
    # H1 / L-1: never attach a sidecar that belongs to a different data file sharing the same stem
    if not _sidecar_matches_file(d, npz):
        raise _OfAnotherCapture(f"sidecar data_file {d.get('data_file')!r} does not match {npz.name!r}")
    # Always derive storage format from the actual data file suffix so a mismatched sidecar cannot break loads
    fmt = detect_storage_format(npz)
    return CaptureRecord(
        npz, str(d.get("name") or npz.stem), str(d.get("notes", "")), datetime.fromisoformat(d["created"]),
        int(d["points"]), [int(c) for c in d["channels"]],
        {str(k): str(v) for k, v in dict(d.get("settings", {})).items()}, str(d.get("client", "")),
        list(d.get("analyses", [])),
        group=dict(d["group"]) if isinstance(d.get("group"), dict) else None,
        math=to_json(parse_defs(d.get("math", []))),
        storage_format=fmt)


def _file_version(npz: Path) -> tuple[int, int, int, int]:
    stat = npz.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _sidecar_stamp(side: Path) -> tuple[int, int] | None:
    """(mtime_ns, size) of a sidecar file as it is now; None when it cannot be stat-ed."""
    try:
        stat = side.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


class MathChangedError(OSError):
    """The capture's math changed on disk between the caller's edit and the write: nothing was
    written (`Library.set_math`'s `expected_math` compare-and-swap, math F1)."""


def _check_current(rec: CaptureRecord) -> None:
    try:
        version = _file_version(rec.npz)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{rec.npz.name} is no longer in the library") from exc
    if rec._file_version is not None and version != rec._file_version:
        raise OSError(f"{rec.npz.name} changed on disk. Reopen it from the library and try again.")


def capture_record(npz: Path, bare_cache: dict | None = None, *, tries: int = 1) -> CaptureRecord:
    """`tries`: how often a sidecar that is there but cannot be opened (it is being replaced, or locked for a
    moment) is read, `READ_DELAY` apart. More than once is not for the GUI thread."""
    try:
        version = _file_version(npz)
    except OSError:
        return _from_npz(npz)
    side = npz.with_suffix(".json")
    try:
        # The stamp goes before the read, never after: a rewrite landing in the gap would otherwise
        # label the old bytes with the new file's stamp, and the freshness check would take the old
        # bytes as current (review, fix round 2). Stamp-then-read can only ever leave the stamp
        # older than the disk, which the next freshness check rejects - the safe direction.
        while True:
            stamp = _sidecar_stamp(side)
            try:
                raw = side.read_bytes()
                break
            except OSError:
                tries -= 1
                if tries <= 0 or not side.exists():
                    raise
                time.sleep(READ_DELAY)
        return replace(_parse_sidecar(npz, raw), _file_version=version, _sidecar_version=stamp)
    except (_OfAnotherCapture, FileNotFoundError):
        damaged = ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        damaged = (f"The settings file {side.name} cannot be read ({type(e).__name__}): the name, notes, settings and "
                   "analyses of this capture are missing here")
    hit = bare_cache.get(npz) if bare_cache is not None else None
    if hit is not None and hit[0] == version:
        # copies, never the cache's own lists: a write on one read must not advance the next read
        # of the same bare .npz (final review round 2, R-A6)
        return replace(hit[1], channels=list(hit[1].channels), math=list(hit[1].math),
                       analyses=list(hit[1].analyses), damaged=damaged)
    rec = _from_npz(npz)
    rec._file_version = version
    if bare_cache is None:
        rec.damaged = damaged
        return rec
    bare_cache[npz] = (version, rec)
    return replace(rec, channels=list(rec.channels), math=list(rec.math), analyses=list(rec.analyses), damaged=damaged)


def reload(rec: CaptureRecord) -> CaptureRecord:
    """`rec` as stored now (a caller's record may predate analyses or a rename). Unreadable: `rec` itself."""
    if rec.error or not rec.npz.exists():
        return rec
    fresh = capture_record(rec.npz)
    return rec if fresh.error else fresh


def sidecar_current(rec: CaptureRecord) -> bool:
    """True when `rec`'s sidecar data is what the disk holds now: the stamp taken when its sidecar
    was read matches the sidecar's (mtime_ns, size) now. A record read from the .npz alone carries
    no stamp, and an unreadable sidecar carries none either: neither is ever current."""
    return rec._sidecar_version is not None and rec._sidecar_version == _sidecar_stamp(rec.sidecar)


def sidecar_absent(rec: CaptureRecord) -> bool:
    """True when `rec`'s metadata is confirmed absent: the .npz is readable and the sidecar file
    does not exist - checked now (the file system), never cached from an old listing. A valid
    capture with no sidecar (an Open of an outside .npz, a Capture all save whose metadata write
    warned) is usable: viewable, analysable and math-editable; its writes still compare-and-swap,
    and refuse if a sidecar has appeared since with different math (final review I1, R-A4). A
    sidecar that exists but could not be read or parsed is not absent: it keeps the disabled
    "couldn't read - retrying" treatment."""
    if rec.error or not rec.npz.exists():
        return False
    return not rec.sidecar.exists()


def reload_verified(rec: CaptureRecord) -> CaptureRecord | None:
    """`rec` as stored now, but only when the sidecar read is verified: None when it could not be
    read or parsed. A bare .npz record is not the capture's content - caching it as the latest
    saved would let Analyse's next edit erase what the disk holds (math F1)."""
    fresh = capture_record(rec.npz)
    return fresh if not fresh.error and sidecar_current(fresh) else None


def snapshot_sidecar(rec: CaptureRecord) -> tuple[CaptureRecord, bytes | None]:
    """Read `rec`'s sidecar bytes and parsed record together under `record_lock`."""
    if rec.error or not rec.npz.exists():
        return rec, None
    with record_lock(rec.sidecar):
        if rec.sidecar.exists():
            raw = rec.sidecar.read_bytes()
            try:
                return _parse_sidecar(rec.npz, raw), raw
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return reload(rec), raw
        return reload(rec), None


def _reserved(npz: Path) -> bool:
    try:
        return npz.stat().st_size == 0 and not npz.with_suffix(".json").exists()
    except OSError:
        return False


def _write_capture(cap: Capture, npz: Path, *, storage_format: str = "npz") -> None:
    """The capture data, written atomically: a temp file in the same folder, then os.replace into place.

    `Capture.save` truncates and rewrites the file it is given, so a crash (or a full disk) while it
    writes would leave a half-written capture in the library: it would be listed as a capture that cannot
    be read, and the user's capture would be gone. The temp file is in the same folder (os.replace is
    only atomic there) and never looks like a capture."""
    if storage_format == "npz":
        tmp = npz.with_name(f"{TMP_PREFIX}{uuid.uuid4().hex}.npz")
        try:
            cap.save(tmp)
            os.replace(tmp, npz)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    else:
        save_capture_data(cap, npz, fmt=storage_format)


class Library:
    def __init__(self, captures_dir: Path):
        self.dir = Path(captures_dir)
        self._lock = threading.RLock()
        self._saving: set[Path] = set()         # capture data files this library is writing: not listed yet
        self._bare: dict[Path, tuple] = {}      # data file without sidecar -> (file version, record)

    def save_capture(self, cap: Capture, *, name: str, notes: str = "", settings: dict[str, str],
                     client: str = "MetriDeck", group: dict | None = None,
                     math: list[dict] | None = None,
                     captures_dir: Path | None = None,
                     storage_format: str = "auto") -> CaptureRecord:
        """Writes the record, with `group` if it is one instrument's part of a Capture all: the id of the
        bench run, when it started and which instruments were in it. A log groups the waveforms it saved the
        same way, and adds the CSV it wrote them beside, so the Library can say which log a capture came from
        and where that log is. The run's outcome is written separately, once, by `write_group_manifest`: this
        record is never rewritten to say what happened to the others."""
        target_dir = self.dir if captures_dir is None else Path(captures_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        equal_lengths = len({len(tr.volts) for tr in cap.traces.values()}) <= 1
        actual_fmt, fmt_notice = resolve_storage_format(
            storage_format, cap.points, equal_lengths=equal_lengths
        )
        ext = format_extension(actual_fmt)
        stem = f"{cap.timestamp:%Y-%m-%d_%H%M%S}_{safe_name(name)}"
        npz, n = target_dir / f"{stem}{ext}", 1

        def siblings_free() -> bool:
            return not npz.with_suffix(".json").exists() and not any(
                npz.with_suffix(sfx).exists() for sfx in CAPTURE_SUFFIXES if sfx != ext
            )

        while True:                         # reserve the stem atomically: no sibling data file or sidecar may share it (H1)
            if siblings_free():
                try:
                    with open(npz, "xb"):
                        pass
                except FileExistsError:
                    pass
                else:
                    # looked at again with ours in place: of two formats reserved at once, at least one sees the other
                    if siblings_free():
                        break
                    npz.unlink(missing_ok=True)
            n += 1
            npz = target_dir / f"{stem}_{n}{ext}"
        with self._lock:
            self._saving.add(npz)
        published = False
        try:
            with record_lock(npz.with_suffix(".json")):
                _write_capture(cap, npz, storage_format=actual_fmt)  # data first: failed sidecar stays listable
                published = True
                rec = CaptureRecord(npz, name, notes, cap.timestamp, cap.points, sorted(cap.traces),
                                    dict(settings), client, [],
                                    group=dict(group) if group is not None else None,
                                    warning=fmt_notice,
                                    math=to_json(parse_defs(math or [])),
                                    storage_format=actual_fmt,
                                    _file_version=_file_version(npz))
                try:
                    _write_sidecar(rec)
                except Exception as e:
                    if group is not None:
                        # Keep the published NPZ recoverable and return a warning for the group manifest
                        # rather than leaving a bare NPZ that the manifest claims was skipped.
                        return replace(
                            rec, group=None,
                            warning=f"metadata sidecar was not saved ({e}); group and settings metadata were not written",
                        )
                    raise
                rec._sidecar_version = _sidecar_stamp(npz.with_suffix(".json"))
                return rec
        except BaseException:
            if not published:
                try:
                    npz.unlink()            # release the empty reservation after a failed save
                except OSError:
                    pass
            raise
        finally:
            with self._lock:
                self._saving.discard(npz)

    def group_dir(self, captures_dir: Path | None = None) -> Path:
        """Where a Capture all's manifest lives: a folder of its own, so a manifest is never listed as a
        capture and a capture's folder never has to be scanned for one."""
        return (self.dir if captures_dir is None else Path(captures_dir)) / GROUPS_DIR

    def write_group_manifest(self, manifest: dict, *, captures_dir: Path | None = None) -> Path:
        """One file per Capture all, written whole, and only when every instrument in it has been answered.

        Written atomically (a temp file beside it, then os.replace), so a reader never sees half a manifest.
        It is the only place the outcome of a run is kept: the records themselves are written once, each with
        the group it belongs to, and are never rewritten to say who was skipped. Rewriting a manifest (the
        same group id again) changes nothing else, so a rerun cannot disturb the captures."""
        path = self._manifest_path(str(manifest.get("id") or ""), captures_dir=captures_dir)
        if path is None:
            raise ValueError(f"{manifest.get('id')!r} is not a Capture all id")
        atomic_write_text(path, json.dumps(manifest, indent=2))
        return path

    def group_manifest(self, group_id: str | None) -> dict | None:
        """The outcome of a Capture all, as written and normalised; None if there is no manifest for it (or
        it is half written or not a JSON object)."""
        path = self._manifest_path(str(group_id or ""))
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return _normalize_manifest(data)

    def list_group_manifests(self) -> dict[str, dict]:
        """Every readable Capture all manifest in the library, keyed by group id."""
        gdir = self.group_dir()
        if not gdir.is_dir():
            return {}
        manifests: dict[str, dict] = {}
        try:
            paths = sorted(gdir.glob("*.json"))
        except OSError:
            return {}
        for path in paths:
            gid = path.stem
            manifest = self.group_manifest(gid)
            if manifest is not None:
                manifests[gid] = manifest
        return manifests

    def _manifest_path(self, group_id: str, captures_dir: Path | None = None) -> Path | None:
        """A manifest path only for an id that can be one: never a path out of the groups folder."""
        if not _GROUP_ID.match(group_id):
            return None
        return self.group_dir(captures_dir) / f"{group_id}.json"

    def list_captures(self) -> list[CaptureRecord]:
        """Every capture, newest first. A capture still being saved is left out: one this library writes,
        or an empty reserved file without a sidecar (another MetriDeck is about to write it)."""
        if not self.dir.is_dir():
            return []
        with self._lock:
            saving = set(self._saving)
        candidates = [
            p for suffix in CAPTURE_SUFFIXES for p in self.dir.glob(f"*{suffix}")
            if p not in saving and p.is_file() and not _reserved(p) and not p.name.startswith(TMP_PREFIX)
        ]
        recs = [capture_record(p, self._bare, tries=READ_TRIES) for p in candidates]
        recs.sort(key=lambda r: (r.created_epoch_seconds, r.npz.name), reverse=True)
        return recs

    def open_external(self, path: Path) -> CaptureRecord:
        return capture_record(Path(path))

    def _fresh(self, rec: CaptureRecord) -> CaptureRecord:
        """The record as stored on disk now (callers may hold a stale object). Without a sidecar: the
        disk holds no math and no analyses - the record starts from empty lists - but the capture's
        description is the caller's, copied: a save whose metadata write warned recovers its name,
        notes, settings and client on the next write instead of the file stem (final review round 3,
        R-A10). The caller's own object is never the disk's truth: deleted or never-written math and
        analyses are not written back (R-A5). An unreadable sidecar raises instead: writing over it
        would wipe the user's entries, name and notes."""
        side = rec.sidecar
        if not side.exists():
            if rec.error:
                raise ValueError(f"{rec.npz} is not a usable capture: {rec.error}")
            fresh = _from_npz(rec.npz)
            if fresh.error:
                raise ValueError(f"{rec.npz} is not a usable capture: {fresh.error}")
            return replace(fresh, name=rec.name, notes=rec.notes,
                           settings=dict(rec.settings), client=rec.client,
                           group=dict(rec.group) if rec.group is not None else None,
                           hint_group=rec.hint_group, warning=rec.warning,
                           _file_version=rec._file_version)
        for attempt in range(READ_TRIES):
            try:
                return replace(_parse_sidecar(rec.npz, side.read_bytes()), _file_version=rec._file_version)
            except OSError as e:                # transient (OneDrive / antivirus lock): try again
                err = e
                if attempt < READ_TRIES - 1:
                    time.sleep(READ_DELAY)
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                err = e
                break
        raise OSError(f"couldn't read {side}; not overwriting it ({err})")

    def _update(self, rec: CaptureRecord, change) -> CaptureRecord:
        with record_lock(rec.sidecar):
            _check_current(rec)
            if _reserved(rec.npz):
                raise OSError(f"{rec.npz.name} is an empty capture. If it is still saving, wait and try again.")
            new = self._fresh(rec)
            new = replace(new, analyses=list(new.analyses))
            if change(new) is False:       # the change found nothing to do: no rewrite
                return new
            _check_current(rec)            # also catch changes by programs outside MetriDeck
            try:
                _write_sidecar(new)
            except PermissionError as exc:
                raise OSError(f"Could not save changes to {rec.sidecar.name}. "
                              f"Close any program using the file and check folder permissions. ({exc})") from exc
        return new

    def rename(self, rec: CaptureRecord, name: str) -> CaptureRecord:
        return self._update(rec, lambda r: setattr(r, "name", name))

    def set_notes(self, rec: CaptureRecord, notes: str) -> CaptureRecord:
        return self._update(rec, lambda r: setattr(r, "notes", notes))

    def add_analysis(self, rec: CaptureRecord, entry: dict, *,
                     still_valid: Callable[[CaptureRecord], bool] | None = None) -> CaptureRecord:
        """Record a run. A stored run of the same tool, channel and parameters is replaced (re-running a
        tool doesn't pile up copies in the report), keeping its place in the list. `still_valid` is asked of
        the record as stored now, under the record lock: when it says no, nothing is stored."""
        def change(r: CaptureRecord) -> bool | None:
            if still_valid is not None and not still_valid(r):
                return False
            same = next((i for i, e in enumerate(r.analyses) if isinstance(e, dict) and _same_run(e, entry)), None)
            if same is None:
                r.analyses.append(entry)
            else:
                r.analyses[same] = entry
        new = self._update(rec, change)
        rec.analyses[:] = new.analyses
        return new

    def set_math(self, rec: CaptureRecord, math: list[dict], analyses: list[dict] | None = None, *,
                 refresh: Callable[[list], list] | None = None,
                 expected_math: list[dict] | None = None) -> CaptureRecord:
        """Store the capture's math-channel definitions in one write, with the analyses when given. `refresh`
        maps the analyses read fresh from the sidecar, under the record lock, to the list to store, so an
        analysis added since the caller read its record is kept. Each definition is kept as given, so an op
        this Scope Desk does not know survives the rewrite.

        `expected_math` is the list the caller edited from (compare-and-swap): under the record lock, the
        math read fresh from the sidecar must equal it - normalised the same way a read normalises - or
        nothing is written and `MathChangedError` says so. With no sidecar under the lock, the disk's math
        is the empty list: a deleted sidecar is never the caller's own stale record. A write then never
        replaces a math list the caller never saw (math F1: an edit made from a stale record). `None`
        keeps today's behaviour."""
        expected = None if expected_math is None else to_json(parse_defs(expected_math))

        def change(r: CaptureRecord) -> None:
            if expected is not None:
                # The disk's math: the sidecar's content when it exists, else the empty list. A
                # deleted sidecar is not the caller's own stale record - the comparison must not
                # pass on it (final review C1, ledger triage on library.py:481). Checked under the
                # record lock, where `change` runs.
                on_disk = r.math if rec.sidecar.exists() else []
                if on_disk != expected:
                    raise MathChangedError(f"{rec.npz.name}: the math changed on disk after this edit was made")
            r.math = copy.deepcopy(list(math))
            if analyses is not None:
                r.analyses = copy.deepcopy(list(analyses))
            elif refresh is not None:
                r.analyses = copy.deepcopy(list(refresh(r.analyses)))
        new = self._update(rec, change)
        rec.math[:] = new.math
        if analyses is not None or refresh is not None:
            rec.analyses[:] = new.analyses
        return new

    def remove_analysis(self, rec: CaptureRecord, entry: dict) -> CaptureRecord:
        """Remove the stored run equal to `entry` (by tool, channel and parameters)."""
        def change(r: CaptureRecord) -> None:
            r.analyses[:] = [e for e in r.analyses if not (isinstance(e, dict) and _same_run(e, entry))]
        new = self._update(rec, change)
        rec.analyses[:] = new.analyses
        return new

    def delete(self, rec: CaptureRecord) -> None:
        with record_lock(rec.sidecar):
            _check_current(rec)
            if _reserved(rec.npz):
                raise OSError(f"{rec.npz.name} is an empty capture. If it is still saving, wait and try again.")
            paths = [rec.npz]
            if rec.sidecar.exists() and _sidecar_belongs_to(rec.sidecar, rec.npz):
                paths.append(rec.sidecar)
            trash.to_recycle_bin(paths)

    # ---- OpenLCR sweeps, batches, screenshots, and group queries ----------------------------------

    def lcr_sweeps_dir(self, captures_dir: Path | None = None) -> Path:
        return (self.dir if captures_dir is None else Path(captures_dir)) / LCR_SWEEPS_DIR

    def lcr_batches_dir(self, captures_dir: Path | None = None) -> Path:
        return (self.dir if captures_dir is None else Path(captures_dir)) / LCR_BATCHES_DIR

    def screenshots_dir(self, captures_dir: Path | None = None) -> Path:
        return (self.dir if captures_dir is None else Path(captures_dir)) / SCREENSHOTS_DIR

    def save_lcr_sweep(
        self,
        sweep: SweepResult,
        *,
        name: str | None = None,
        notes: str | None = None,
        instrument: str = "openlcr",
        group: dict | None = None,
        captures_dir: Path | None = None,
    ) -> LcrSweepRecord:
        """Persist an OpenLCR frequency sweep as JSON + companion CSV under `lcr_sweeps/`."""
        title = name if name is not None else (sweep.name or "LCR sweep")
        note_text = notes if notes is not None else (sweep.notes or "")
        created = _parse_iso_datetime(sweep.started, self.dir)
        folder = self.lcr_sweeps_dir(captures_dir)
        stem = f"{created:%Y-%m-%d_%H%M%S}_{safe_name(title)}"
        target = _reserve_unique_stem(folder, stem, SWEEP_SUFFIX)
        payload = {
            "format": 1,
            "kind": "lcr_sweep",
            "name": title,
            "notes": note_text,
            "created": created.isoformat(),
            "instrument": instrument,
            "group": dict(group) if group is not None else None,
            "sweep": sweep.to_dict(),
        }
        rec = LcrSweepRecord(
            path=target,
            name=title,
            notes=note_text,
            created=created,
            instrument=instrument,
            points=len(sweep.points),
            func=sweep.func,
            sec=sweep.sec,
            group=dict(group) if group is not None else None,
        )
        try:
            atomic_write_text(target, json.dumps(payload, indent=2))
            _write_csv_rows_atomic(rec.csv_path, sweep.to_csv_rows())
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return rec

    def list_lcr_sweeps(self) -> list[LcrSweepRecord]:
        """List saved OpenLCR sweeps, newest first."""
        folder = self.lcr_sweeps_dir()
        if not folder.is_dir():
            return []
        records: list[LcrSweepRecord] = []
        for path in folder.glob(f"*{SWEEP_SUFFIX}"):
            if path.is_file():
                with contextlib.suppress(FileNotFoundError):        # deleted just now
                    records.append(sweep_record(path))
        records.sort(key=lambda r: (r.created_epoch_seconds, r.path.name), reverse=True)
        return records

    def save_lcr_batch(
        self,
        batch: BatchResult,
        *,
        name: str | None = None,
        notes: str | None = None,
        instrument: str = "openlcr",
        group: dict | None = None,
        captures_dir: Path | None = None,
    ) -> LcrBatchRecord:
        """Persist an OpenLCR component batch as JSON + companion CSV under `lcr_batches/`."""
        title = name if name is not None else (batch.name or "LCR batch")
        note_text = notes if notes is not None else (batch.notes or "")
        created = _parse_iso_datetime(batch.started, self.dir)
        folder = self.lcr_batches_dir(captures_dir)
        stem = f"{created:%Y-%m-%d_%H%M%S}_{safe_name(title)}"
        target = _reserve_unique_stem(folder, stem, BATCH_SUFFIX)
        payload = {
            "format": 1,
            "kind": "lcr_batch",
            "name": title,
            "notes": note_text,
            "created": created.isoformat(),
            "instrument": instrument,
            "group": dict(group) if group is not None else None,
            "batch": batch.to_dict(),
        }
        rec = LcrBatchRecord(
            path=target,
            name=title,
            notes=note_text,
            created=created,
            instrument=instrument,
            total=len(batch.rows),
            pass_count=batch.pass_count,
            fail_count=batch.fail_count,
            open_count=batch.open_count,
            group=dict(group) if group is not None else None,
        )
        try:
            atomic_write_text(target, json.dumps(payload, indent=2))
            _write_csv_rows_atomic(rec.csv_path, batch.to_csv_rows())
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return rec

    def list_lcr_batches(self) -> list[LcrBatchRecord]:
        """List saved OpenLCR component batches, newest first."""
        folder = self.lcr_batches_dir()
        if not folder.is_dir():
            return []
        records: list[LcrBatchRecord] = []
        for path in folder.glob(f"*{BATCH_SUFFIX}"):
            if path.is_file():
                with contextlib.suppress(FileNotFoundError):        # deleted just now
                    records.append(batch_record(path))
        records.sort(key=lambda r: (r.created_epoch_seconds, r.path.name), reverse=True)
        return records

    def save_screenshot(
        self,
        data: bytes,
        *,
        name: str,
        ext: str = ".png",
        captures_dir: Path | None = None,
    ) -> Path:
        """Save an instrument screen dump (Fluke PNG or OpenLCR BMP) atomically under `screenshots/`."""
        suffix = ext if ext.startswith(".") else f".{ext}"
        folder = self.screenshots_dir(captures_dir)
        stem = f"{datetime.now():%Y-%m-%d_%H%M%S}_{safe_name(name)}"
        target = _reserve_unique_stem(folder, stem, suffix)
        tmp = target.with_name(f".shot-tmp-{uuid.uuid4().hex}{suffix}")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
            return target
        except BaseException:
            tmp.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
            raise

    def captures_in_group(self, group_id: str) -> list[CaptureRecord]:
        """All captures belonging to `group_id`, ordered oldest to newest."""
        matches = [
            rec for rec in self.list_captures()
            if isinstance(rec.group, dict) and rec.group.get("id") == group_id
        ]
        matches.sort(key=lambda r: (r.created_epoch_seconds, r.npz.name))
        return matches
