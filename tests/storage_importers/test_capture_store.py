"""Tests for Phase 3A-3 pluggable CaptureStore (NPZ, Parquet, HDF5), Library integration, and deep-capture Reports."""
from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timezone

import numpy as np
import pytest

from metrideck.records.library import Library, capture_fingerprint
from metrideck.records.report import DEEP_CSV_LIMIT, export_report
from metrideck.storage import (
    CaptureStore,
    load_capture_data,
    resolve_storage_format,
    save_capture_data,
)
from metrideck.waveform import Capture, Trace


def _sample_capture(n: int = 2000, *, channels: tuple[int, ...] = (1, 2), with_envelope: bool = False) -> Capture:
    srate = 1_000_000.0
    t = np.arange(n, dtype=np.float64) / srate
    traces: dict[int, Trace] = {}
    for ch in channels:
        volts = np.sin(2.0 * np.pi * (1000.0 * ch) * t) * ch
        env = (volts - 0.1, volts + 0.1) if with_envelope else None
        traces[ch] = Trace(
            channel=ch,
            volts=volts,
            srate=srate,
            vdiv=1.0 * ch,
            offset=0.25 * ch,
            trigger_offset=n // 3,
            sample_resolution=0.001,
            unit="V" if ch != 3 else "A",
            envelope=env,
        )
    return Capture(
        traces=traces,
        triggered=True,
        timestamp=datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc),
        fresh=False,
    )


# ---- Fake in-memory h5py module for deterministic offline HDF5 tests -----------------------------

class _FakeDataset:
    def __init__(self, data: np.ndarray) -> None:
        self._arr = np.array(data, copy=True)
        self.shape = self._arr.shape
        self.attrs: dict = {}

    def __getitem__(self, key):
        return self._arr[key]


class _FakeGroup:
    def __init__(self) -> None:
        self.attrs: dict = {}
        self._items: dict[str, object] = {}

    def create_group(self, name: str) -> "_FakeGroup":
        g = _FakeGroup()
        self._items[name] = g
        return g

    def create_dataset(self, name: str, data, **_kw) -> _FakeDataset:
        ds = _FakeDataset(np.asarray(data))
        self._items[name] = ds
        return ds

    def __contains__(self, name: str) -> bool:
        return name in self._items

    def __getitem__(self, name: str):
        return self._items[name]


class _FakeH5File(_FakeGroup):
    def __init__(self, path, mode="r") -> None:
        super().__init__()
        self._path = path
        self._mode = mode
        if mode == "r":
            import pickle
            with open(path, "rb") as fh:
                self.attrs, self._items = pickle.loads(fh.read())

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self._mode == "w":
            import pickle
            with open(self._path, "wb") as fh:
                fh.write(pickle.dumps((self.attrs, self._items)))


def _install_fake_h5py(monkeypatch):
    """Install a minimal file-backed fake h5py module for deterministic offline HDF5 tests."""
    mod = types.ModuleType("h5py")
    mod.File = _FakeH5File  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "h5py", mod)
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: True)


# ---- Format resolution & fallbacks ---------------------------------------------------------------

def test_resolve_storage_format_auto_and_missing_optional_fallbacks(monkeypatch):
    # <= 1M pts always stays npz in auto mode
    assert resolve_storage_format("auto", 500_000) == ("npz", None)
    assert resolve_storage_format("auto", 1_000_000) == ("npz", None)

    # > 1M pts uses parquet when available
    monkeypatch.setattr("metrideck.storage.capture_store.has_parquet", lambda: True)
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: False)
    assert resolve_storage_format("auto", 2_000_000) == ("parquet", None)

    # > 1M pts uses hdf5 if parquet missing and hdf5 available
    monkeypatch.setattr("metrideck.storage.capture_store.has_parquet", lambda: False)
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: True)
    assert resolve_storage_format("auto", 2_000_000) == ("hdf5", None)

    # > 1M pts falls back gracefully to npz with clear notice if neither installed
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: False)
    fmt, notice = resolve_storage_format("auto", 2_000_000)
    assert fmt == "npz"
    assert notice is not None and "pyarrow" in notice

    # Explicit request for missing backend raises ImportError with pip install hint
    with pytest.raises(ImportError, match=r"metrideck\[parquet\]"):
        resolve_storage_format("parquet", 1000)
    with pytest.raises(ImportError, match=r"metrideck\[hdf5\]"):
        resolve_storage_format("hdf5", 1000)


def test_auto_unequal_lengths_fallback_explicit_suffix_and_stem_collision_h1_m1_l1(tmp_path, monkeypatch):
    """H1, M1, L1: stem collision prevention, sidecar data_file check, unequal-length fallback, explicit suffix."""
    pytest.importorskip("pyarrow")
    # M1: >1M pts with unequal channel lengths must fall back from Parquet to npz (when h5py absent) instead of crashing
    monkeypatch.setattr("metrideck.storage.capture_store.has_parquet", lambda: True)
    monkeypatch.setattr("metrideck.storage.capture_store.has_hdf5", lambda: False)
    fmt, notice = resolve_storage_format("auto", 1_500_000, equal_lengths=False)
    assert fmt == "npz"
    assert notice is not None and "equal lengths" in notice

    # L1: explicit .parquet suffix with fmt='auto' on a small capture honors .parquet!
    small = _sample_capture(n=500, channels=(1,))
    saved, actual, _ = save_capture_data(small, tmp_path / "explicit.parquet", fmt="auto")
    assert actual == "parquet"
    assert saved.name == "explicit.parquet"

    # H1: bare X.npz in Library does NOT get overwritten or share a sidecar with a Parquet save of the same name/timestamp!
    lib = Library(tmp_path / "lib_h1")
    ts = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    cap_a = _sample_capture(n=400, channels=(1,))
    bare_npz = lib.dir / f"{ts:%Y-%m-%d_%H%M%S}_Same.npz"
    lib.dir.mkdir(parents=True, exist_ok=True)
    cap_a.save(bare_npz)

    rec_pq = lib.save_capture(cap_a, name="Same", settings={"Model": "SDS804X HD"}, storage_format="parquet")
    assert rec_pq.data_file.stem != bare_npz.stem
    assert rec_pq.data_file.suffix == ".parquet"

    listed = {r.data_file.name: r for r in lib.list_captures()}
    assert listed[bare_npz.name].storage_format == "npz"
    assert listed[rec_pq.data_file.name].storage_format == "parquet"
    assert listed[bare_npz.name].load_capture().points == 400
    assert listed[rec_pq.data_file.name].load_capture().points == 400

    # H1: even if a mismatched sidecar manually shares a stem with bare.npz, data_file mismatch keeps bare.npz as npz!
    rogue_sidecar = bare_npz.with_suffix(".json")
    rogue_sidecar.write_text(
        json.dumps({
            "name": "Other",
            "notes": "",
            "created": ts.isoformat(),
            "points": 999,
            "channels": [1],
            "settings": {},
            "client": "test",
            "analyses": [],
            "storage_format": "parquet",
            "data_file": "other.parquet",
        }),
        encoding="utf-8",
    )

    # L-1: an externally copied X.parquet next to a legacy X.npz + X.json (no data_file)
    # must NOT hijack X.json's metadata AND deleting X.parquet must NOT delete X.json!
    lib_l1 = Library(tmp_path / "lib_l1")
    lib_l1.dir.mkdir(parents=True, exist_ok=True)
    cap_small = _sample_capture(n=100, channels=(1,))
    cap_big = _sample_capture(n=600, channels=(1,))
    npz_path = lib_l1.dir / "copied_stem.npz"
    cap_small.save(npz_path)
    legacy_json = npz_path.with_suffix(".json")
    legacy_json.write_text(
        json.dumps({
            "name": "Legacy NPZ Name",
            "notes": "belongs to npz",
            "created": ts.isoformat(),
            "points": 100,
            "channels": [1],
            "settings": {},
            "client": "legacy",
            "analyses": [],
        }),
        encoding="utf-8",
    )
    pq_path = lib_l1.dir / "copied_stem.parquet"
    save_capture_data(cap_big, pq_path, fmt="parquet")
    by_name = {r.data_file.name: r for r in lib_l1.list_captures()}
    assert by_name["copied_stem.npz"].name == "Legacy NPZ Name"
    assert by_name["copied_stem.npz"].points == 100
    assert by_name["copied_stem.parquet"].name == "copied_stem"
    assert by_name["copied_stem.parquet"].points == 600
    monkeypatch.setattr("metrideck.records.trash.to_recycle_bin", lambda ps: [x.unlink() for x in ps])
    lib_l1.delete(by_name["copied_stem.parquet"])
    assert not pq_path.exists()
    assert legacy_json.exists() and npz_path.exists()
    reloaded = {r.data_file.name: r for r in lib.list_captures()}[bare_npz.name]
    assert reloaded.storage_format == "npz"
    assert reloaded.name == bare_npz.stem
    assert reloaded.load_capture().points == 400


def test_real_h5py_roundtrip_if_installed(tmp_path):
    """M6: exercises real h5py whenever installed in the environment."""
    pytest.importorskip("h5py")
    cap = _sample_capture(n=1000, channels=(1, 2), with_envelope=True)
    saved, actual, _ = save_capture_data(cap, tmp_path / "real_h5", fmt="hdf5")
    assert actual == "hdf5"
    loaded = load_capture_data(saved, start=100, stop=300)
    assert len(loaded.ch1.volts) == 200
    assert np.allclose(loaded.ch1.volts, cap.ch1.volts[100:300])


# ---- NPZ, Parquet & HDF5 round-trip + slice-on-read ---------------------------------------------

@pytest.mark.parametrize("fmt", ["npz", "parquet"])
def test_capture_store_roundtrip_4ch_envelope_and_slice(tmp_path, fmt):
    if fmt == "parquet":
        pytest.importorskip("pyarrow")
    cap = _sample_capture(n=4000, channels=(1, 2, 3, 4), with_envelope=True)
    store = CaptureStore()
    saved, actual, notice = store.save(cap, tmp_path / "demo", fmt=fmt)
    assert actual == fmt
    assert notice is None
    assert saved.exists()

    full = store.load(saved)
    assert set(full.traces.keys()) == {1, 2, 3, 4}
    assert full.triggered is True
    assert full.fresh is False
    assert full.ch3.unit == "A"
    assert full.ch1.trigger_index == cap.ch1.trigger_index
    assert full.ch1.sample_resolution == pytest.approx(0.001)
    assert full.ch1.envelope is not None
    assert np.allclose(full.ch1.volts, cap.ch1.volts)
    assert np.allclose(full.ch1.envelope[0], cap.ch1.envelope[0])

    # Slice-on-read
    sliced = store.load(saved, start=500, stop=1500)
    assert len(sliced.ch1.volts) == 1000
    assert np.allclose(sliced.ch1.volts, cap.ch1.volts[500:1500])
    assert sliced.ch1.trigger_index == cap.ch1.trigger_index - 500


def test_capture_store_hdf5_roundtrip_and_slice_on_read(tmp_path, monkeypatch):
    _install_fake_h5py(monkeypatch)
    cap = _sample_capture(n=3000, channels=(1, 2), with_envelope=True)
    saved, actual, notice = save_capture_data(cap, tmp_path / "h5_cap", fmt="hdf5")
    assert actual == "hdf5"
    assert notice is None
    assert saved.suffix == ".h5"

    loaded = load_capture_data(saved)
    assert set(loaded.traces.keys()) == {1, 2}
    assert np.allclose(loaded.ch2.volts, cap.ch2.volts)
    assert loaded.ch2.trigger_index == cap.ch2.trigger_index
    assert loaded.ch2.envelope is not None

    sliced = load_capture_data(saved, start=1000, stop=1400)
    assert len(sliced.ch1.volts) == 400
    assert np.allclose(sliced.ch1.volts, cap.ch1.volts[1000:1400])
    assert sliced.ch1.trigger_index == cap.ch1.trigger_index - 1000


def test_parquet_8m_point_deep_capture_slice_and_fingerprint(tmp_path):
    """Spec §6 exit criterion: 8M-point Parquet capture round-trips cleanly with fast slice-on-read & fingerprint."""
    pytest.importorskip("pyarrow")
    n = 8_000_000
    # float32 keeps test RAM small (~32 MB) while exercising 32 row groups (250k rows each)
    volts = np.linspace(-2.0, 2.0, n, dtype=np.float32)
    tr = Trace(channel=1, volts=volts, srate=1e9, vdiv=1.0, offset=0.0, trigger_offset=n // 2)
    cap = Capture(traces={1: tr}, triggered=True, fresh=True)

    saved, fmt, notice = save_capture_data(cap, tmp_path / "deep8m", fmt="auto")
    assert fmt == "parquet"
    assert notice is None
    assert saved.suffix == ".parquet"

    fp = capture_fingerprint(saved, cap.timestamp)
    assert fp is not None and fp.startswith(f"{saved.stat().st_size}|")

    # Slice across row-group boundary (row groups are 250k rows; 4_249_500..4_250_500 crosses boundary)
    sliced = load_capture_data(saved, start=4_249_500, stop=4_250_500)
    assert len(sliced.ch1.volts) == 1000
    assert np.allclose(sliced.ch1.volts, volts[4_249_500:4_250_500])
    assert sliced.ch1.trigger_index == (n // 2) - 4_249_500


# ---- Library + Deep-Capture Report integration ---------------------------------------------------

def test_library_parquet_and_hdf5_listing_sidecar_fingerprint_and_deep_report(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    _install_fake_h5py(monkeypatch)
    lib = Library(tmp_path / "lib")

    cap_pq = _sample_capture(n=1000, channels=(1, 2))
    rec_pq = lib.save_capture(cap_pq, name="Parquet Cap", settings={"Model": "SDS804X HD"}, storage_format="parquet")
    assert rec_pq.storage_format == "parquet"
    assert rec_pq.data_file.suffix == ".parquet"
    side_data = json.loads(rec_pq.sidecar.read_text(encoding="utf-8"))
    assert side_data["storage_format"] == "parquet"
    assert side_data["data_file"] == rec_pq.data_file.name

    cap_h5 = _sample_capture(n=1000, channels=(1,))
    rec_h5 = lib.save_capture(cap_h5, name="HDF5 Cap", settings={"Model": "DHO804"}, storage_format="hdf5")
    assert rec_h5.storage_format == "hdf5"
    assert rec_h5.data_file.suffix == ".h5"

    listed = lib.list_captures()
    names = {r.name: r for r in listed}
    assert "Parquet Cap" in names and names["Parquet Cap"].storage_format == "parquet"
    assert "HDF5 Cap" in names and names["HDF5 Cap"].storage_format == "hdf5"

    # Rename & load_capture work identically across formats
    renamed = lib.rename(rec_pq, "Renamed PQ")
    assert renamed.name == "Renamed PQ"
    assert renamed.load_capture().points == 1000
    assert capture_fingerprint(renamed.data_file, renamed.created) is not None

    # Deep capture (> 500k pts) report omits raw CSV dump, links .parquet, and creates valid .xlsx!
    n_deep = DEEP_CSV_LIMIT + 10_000
    deep_v = np.sin(np.linspace(0, 20 * np.pi, n_deep, dtype=np.float32))
    deep_cap = Capture(
        traces={1: Trace(channel=1, volts=deep_v, srate=1e7, vdiv=1.0, offset=0.0)},
        triggered=True,
        fresh=True,
    )
    deep_rec = lib.save_capture(deep_cap, name="Deep 510k", settings={"Model": "SDS804X HD"}, storage_format="parquet")
    report_dir = export_report(
        [deep_rec],
        name="Deep Report",
        sections={"details": True, "key_numbers": True, "waveform_chart": True, "links": True},
        reports_dir=tmp_path / "reports",
    )
    assert (report_dir / "Deep Report.xlsx").exists()
    assert (report_dir / deep_rec.data_file.name).exists()
    # Raw per-channel CSV must be omitted for >500k pt capture!
    assert list(report_dir.glob("*_ch1.csv")) == []


@pytest.mark.parametrize("fmt", ["npz", "parquet", "hdf5"])
def test_a_dimensionless_trace_stays_dimensionless(tmp_path, monkeypatch, fmt):
    if fmt == "parquet":
        pytest.importorskip("pyarrow")
    if fmt == "hdf5":
        _install_fake_h5py(monkeypatch)
    cap = _sample_capture(50, channels=(1,))
    cap.traces[1].unit = ""
    path, _fmt, _notice = save_capture_data(cap, tmp_path / "ratio", fmt=fmt)
    assert load_capture_data(path).ch1.unit == ""


def test_two_formats_never_share_a_stem_when_saved_at_the_same_time(tmp_path, monkeypatch):
    """The name is free when both look, and each then reserves its own kind of file: the sidecar of one
    would take the place of the other's."""
    pytest.importorskip("pyarrow")
    import threading

    from metrideck.records import library as library_mod

    both_looked = threading.Barrier(2, timeout=2)
    real_exists, looked = library_mod.Path.exists, threading.local()

    def exists(path):
        found = real_exists(path)
        if path.suffix == ".json" and not getattr(looked, "once", False):
            looked.once = True
            try:
                both_looked.wait()
            except threading.BrokenBarrierError:
                pass
        return found

    monkeypatch.setattr(library_mod.Path, "exists", exists)
    library, records = Library(tmp_path), []

    def save(fmt):
        records.append(library.save_capture(_sample_capture(50), name="same", notes=fmt, settings={},
                                            storage_format=fmt))

    threads = [threading.Thread(target=save, args=(fmt,)) for fmt in ("npz", "parquet")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len({rec.npz.stem for rec in records}) == 2
    assert {rec.notes for rec in library.list_captures()} == {"npz", "parquet"}
