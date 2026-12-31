import json
import os
from datetime import datetime
from pathlib import Path

import platformdirs
import pytest

from metrideck import config
from metrideck.records import library, trash
from metrideck.config import DeskConfig
from metrideck.records.library import Library, safe_name

from .conftest import make_capture

_REAL_DOCUMENTS_PATH = platformdirs.user_documents_path
_REAL_DOCUMENTS_DIR = config.documents_dir      # the desk conftest points it at a temp folder in tests


def test_config_defaults_and_roundtrip(tmp_config, monkeypatch):
    monkeypatch.setattr(config, "documents_dir", lambda: Path("X:/Redirected/Documents"))
    cfg = DeskConfig.load()
    assert cfg.theme == "dark"
    assert cfg.captures_dir == Path("X:/Redirected/Documents") / "MetriDeck" / "captures"
    assert cfg.reports_dir == Path("X:/Redirected/Documents") / "MetriDeck" / "reports"
    assert cfg.logs_dir == Path("X:/Redirected/Documents") / "MetriDeck" / "logs"
    assert cfg.report_sections == {} and cfg.window == {}
    cfg.theme = "light"
    cfg.captures_dir = Path("D:/caps")
    cfg.logs_dir = Path("D:/logs")
    cfg.report_sections = {"stats": False}
    cfg.window = {"geometry": "abc"}
    cfg.save()
    raw = json.loads(tmp_config.read_text(encoding="utf-8"))
    assert raw["captures_dir"] == str(Path("D:/caps")) and raw["theme"] == "light"
    again = DeskConfig.load()
    assert again.captures_dir == Path("D:/caps") and again.logs_dir == Path("D:/logs")
    assert (again.theme, again.report_sections, again.window) == ("light", {"stats": False}, {"geometry": "abc"})


def test_config_explicit_path(tmp_path):
    p = tmp_path / "sub" / "c.json"
    cfg = DeskConfig.load(p)
    cfg.theme = "light"
    cfg.save()
    assert DeskConfig.load(p).theme == "light"


def test_config_corrupt_file_gives_defaults(tmp_config):
    tmp_config.write_bytes(b"\xff{not json")
    assert DeskConfig.load().theme == "dark"
    tmp_config.write_text('{"theme": "neon", "window": 3}', encoding="utf-8")
    cfg = DeskConfig.load()
    assert cfg.theme == "dark" and cfg.window == {}


def test_safe_name_cases():
    assert safe_name('a<b>:c"/d\\e|f?g*') == "a_b__c__d_e_f_g_"
    assert safe_name(" x.. ") == "x"
    assert safe_name("") == "capture"
    assert safe_name("a   b\x01c") == "a b_c"
    assert len(safe_name("y" * 200)) == 80


def test_save_writes_npz_before_sidecar(tmp_path, monkeypatch):
    lib = Library(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(library, "_write_sidecar", boom)
    with pytest.raises(OSError):
        lib.save_capture(make_capture(), name="sq", settings={})
    npzs = list(tmp_path.glob("*.npz"))
    assert len(npzs) == 1
    recs = lib.list_captures()
    assert len(recs) == 1 and recs[0].name == npzs[0].stem and recs[0].error is None


def test_save_roundtrip_and_name_clash(tmp_path):
    lib = Library(tmp_path / "caps")
    cap = make_capture(points=2000)
    a = lib.save_capture(cap, name="my: test", notes="hello", settings={"CH1 V/div": "1 V"})
    b = lib.save_capture(cap, name="my: test", settings={})
    assert a.npz.name == "2026-11-18_093015_my_ test.npz"
    assert b.npz.name == "2026-11-18_093015_my_ test_2.npz"
    assert a.npz != b.npz and a.sidecar.exists() and b.sidecar.exists()
    got = {r.npz: r for r in lib.list_captures()}[a.npz]
    assert (got.name, got.notes, got.channels, got.points) == ("my: test", "hello", [1, 2], 2000)
    assert got.settings == {"CH1 V/div": "1 V"} and got.client == "MetriDeck"
    assert got.created == cap.timestamp and got.analyses == []
    assert set(json.loads(a.sidecar.read_text(encoding="utf-8"))) == {
        "name", "notes", "created", "points", "channels", "settings", "client", "analyses"}
    assert got.load_capture().ch1.volts.shape == (2000,)


def test_list_handles_bare_corrupt_and_stray(tmp_path):
    make_capture(points=100).save(tmp_path / "bare.npz")
    (tmp_path / "junk.npz").write_bytes(b"garbage")
    (tmp_path / "notes.txt").write_text("x")
    recs = Library(tmp_path).list_captures()
    assert len(recs) == 2
    by = {r.npz.name: r for r in recs}
    assert by["bare.npz"].name == "bare" and by["bare.npz"].error is None and by["bare.npz"].points == 100
    assert by["junk.npz"].error


def test_list_newest_first(tmp_path):
    lib = Library(tmp_path)
    c1, c2 = make_capture(), make_capture()
    from datetime import datetime
    c2.timestamp = datetime(2026, 12, 1, 8, 0, 0)
    lib.save_capture(c1, name="old", settings={})
    lib.save_capture(c2, name="new", settings={})
    assert [r.name for r in lib.list_captures()] == ["new", "old"]


def test_add_analysis_appends(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    lib.add_analysis(rec, {"kind": "fft"})
    lib.add_analysis(rec, {"kind": "stats"})
    assert [e["kind"] for e in rec.analyses] == ["fft", "stats"]
    assert [e["kind"] for e in lib.list_captures()[0].analyses] == ["fft", "stats"]


def test_add_analysis_replaces_the_same_run_and_remove_analysis(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    a = {"tool": "spectrum", "channel": 1, "params": {"unit": "dBV"}, "summary": {"x": 1}}
    b = {"tool": "stats", "channel": 1, "params": {"kind": "periods"}, "summary": {}}
    lib.add_analysis(rec, a)
    lib.add_analysis(rec, b)
    lib.add_analysis(rec, {**a, "summary": {"x": 2}})              # re-run: replaced in place
    lib.add_analysis(rec, {**a, "channel": 2})                     # another channel: a new entry
    stored = lib.list_captures()[0].analyses
    assert [(e["tool"], e["channel"]) for e in stored] == [("spectrum", 1), ("stats", 1), ("spectrum", 2)]
    assert stored[0]["summary"] == {"x": 2}
    lib.remove_analysis(rec, b)
    assert [e["tool"] for e in lib.list_captures()[0].analyses] == ["spectrum", "spectrum"]


def test_rename_keeps_file_and_set_notes(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    r2 = lib.rename(rec, "b b")
    r3 = lib.set_notes(r2, "note")
    assert r3.npz == rec.npz and r3.name == "b b"
    got = lib.list_captures()[0]
    assert (got.name, got.notes, got.npz) == ("b b", "note", rec.npz)


def test_open_external(tmp_path):
    ext = tmp_path / "elsewhere"
    ext.mkdir()
    make_capture().save(ext / "x.npz")
    rec = Library(tmp_path / "lib").open_external(ext / "x.npz")
    assert rec.npz == ext / "x.npz" and rec.name == "x" and rec.channels == [1, 2]


def test_delete_uses_recycle_bin(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    calls = []
    monkeypatch.setattr(trash, "to_recycle_bin", lambda paths: calls.append(list(paths)))
    lib.delete(rec)
    assert calls == [[rec.npz, rec.sidecar]]


def test_documents_dir_resolves_a_real_folder(monkeypatch):
    monkeypatch.setattr(platformdirs, "user_documents_path", _REAL_DOCUMENTS_PATH)     # (nothing is written there)
    path = _REAL_DOCUMENTS_DIR()
    assert path.is_absolute()
    if os.name == "nt":
        assert path.is_dir()


def test_recycle_bin_delegates_to_send2trash_and_normalizes_errors(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def fake_send2trash(paths):
        seen.append(list(paths))

    monkeypatch.setattr(trash.send2trash, "send2trash", fake_send2trash)
    trash.to_recycle_bin([])
    assert seen == []

    target = tmp_path / "a.npz"
    trash.to_recycle_bin([target])
    assert seen == [[os.path.abspath(target)]]

    def boom(_paths):
        raise RuntimeError("trash backend unavailable")

    monkeypatch.setattr(trash.send2trash, "send2trash", boom)
    with pytest.raises(OSError, match="could not move to Trash"):
        trash.to_recycle_bin([target])


def test_failed_sidecar_write_leaves_analyses_unchanged(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    monkeypatch.setattr(library, "_write_sidecar", lambda r: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        lib.add_analysis(rec, {"kind": "fft"})
    assert rec.analyses == []


def test_rename_and_notes_do_not_share_analyses(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    r2 = lib.rename(rec, "b")
    lib.add_analysis(r2, {"kind": "fft"})
    assert rec.analyses == [] and len(r2.analyses) == 1
    r3 = lib.set_notes(r2, "n")
    lib.add_analysis(r3, {"kind": "stats"})
    assert len(r2.analyses) == 1 and len(r3.analyses) == 2


def test_concurrent_saves_same_name_get_distinct_files(tmp_path):
    import threading
    from .conftest import make_capture
    lib = Library(tmp_path / "caps")
    cap = make_capture()
    recs = []

    def go():
        recs.append(lib.save_capture(cap, name="same", settings={}))
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len({r.npz for r in recs}) == 6
    assert all(r.npz.stat().st_size > 0 for r in recs)


def test_stale_record_add_analysis_keeps_other_entries(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    stale = lib.list_captures()[0]                      # a second object for the same npz
    lib.add_analysis(rec, {"kind": "one"})
    fresh = lib.add_analysis(stale, {"kind": "two"})
    assert [e["kind"] for e in fresh.analyses] == ["one", "two"]
    assert [e["kind"] for e in lib.list_captures()[0].analyses] == ["one", "two"]


def test_stale_record_keeps_rename_and_notes(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    stale = lib.list_captures()[0]
    lib.rename(rec, "renamed")
    lib.add_analysis(stale, {"kind": "x"})
    lib.set_notes(stale, "n")
    got = lib.list_captures()[0]
    assert (got.name, got.notes, len(got.analyses)) == ("renamed", "n", 1)


def test_corrupt_sidecar_is_never_overwritten(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    rec.sidecar.write_bytes(b"{ not json")
    for op in (lambda: lib.add_analysis(rec, {"kind": "x"}), lambda: lib.rename(rec, "n"),
               lambda: lib.set_notes(rec, "n")):
        with pytest.raises((OSError, ValueError), match="not overwriting"):
            op()
    assert rec.sidecar.read_bytes() == b"{ not json"


def test_transient_sidecar_read_failure_is_retried(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="keep me", notes="n", settings={})
    lib.add_analysis(rec, {"kind": "one"})
    real, fails = Path.read_bytes, []

    def flaky(self):
        if self.suffix == ".json" and len(fails) < 2:
            fails.append(1)
            raise PermissionError("locked")
        return real(self)
    monkeypatch.setattr(library, "READ_DELAY", 0.0)
    monkeypatch.setattr(Path, "read_bytes", flaky)
    lib.add_analysis(rec, {"kind": "two"})
    monkeypatch.undo()
    got = lib.list_captures()[0]
    assert len(fails) == 2 and [e["kind"] for e in got.analyses] == ["one", "two"]
    assert (got.name, got.notes) == ("keep me", "n")


# ---- final review ----------------------------------------------------------------------

@pytest.mark.parametrize("name, expected", [
    ("CON", "CON_"), ("con", "con_"), ("Prn", "Prn_"), ("AUX", "AUX_"), ("nul", "nul_"), ("COM1", "COM1_"),
    ("com9", "com9_"), ("LPT1", "LPT1_"), ("lpt9", "lpt9_"), ("CON.txt", "CON_.txt"),
    ("nul.tar.gz", "nul_.tar.gz"), ("COM3.npz", "COM3_.npz"), ("con ", "con_"), ("aux.", "aux_")])
def test_safe_name_avoids_windows_device_names(name, expected):
    assert safe_name(name) == expected


def test_safe_name_keeps_near_device_names():
    assert safe_name("CONSOLE") == "CONSOLE"
    assert safe_name("COM10") == "COM10"
    assert safe_name("my con") == "my con"


def test_writes_to_a_deleted_capture_create_no_orphan(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="gone", settings={})
    rec.npz.unlink()
    rec.sidecar.unlink()
    for write in (lambda: lib.add_analysis(rec, {"tool": "measure"}), lambda: lib.rename(rec, "x"),
                  lambda: lib.set_notes(rec, "n")):
        with pytest.raises(FileNotFoundError):
            write()
    assert list(tmp_path.iterdir()) == []


def test_deleted_npz_with_sidecar_left_is_not_rewritten(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="gone", settings={})
    rec.npz.unlink()                          # the sidecar is going too (Recycle Bin in two steps)
    before = rec.sidecar.read_bytes()
    with pytest.raises(FileNotFoundError):
        lib.add_analysis(rec, {"tool": "measure"})
    assert rec.sidecar.read_bytes() == before


def test_failed_npz_save_removes_the_reserved_file(tmp_path, monkeypatch):
    from metrideck.waveform import Capture

    def boom(self, path):
        raise OSError("disk full")
    monkeypatch.setattr(Capture, "save", boom)
    lib = Library(tmp_path)
    with pytest.raises(OSError, match="disk full"):
        lib.save_capture(make_capture(), name="x", settings={})
    assert list(tmp_path.iterdir()) == []


def test_capture_being_saved_is_not_listed(tmp_path, monkeypatch):
    from metrideck.waveform import Capture
    lib = Library(tmp_path)
    seen = []
    real = Capture.save

    def save(self, path):
        seen.append(lib.list_captures())            # listed while the data is being written
        real(self, path)
        seen.append(lib.list_captures())            # written, sidecar not yet
    monkeypatch.setattr(Capture, "save", save)
    rec = lib.save_capture(make_capture(), name="x", settings={})
    assert seen == [[], []]
    assert [r.npz for r in lib.list_captures()] == [rec.npz]


def test_reserved_empty_npz_without_sidecar_is_not_listed(tmp_path):
    (tmp_path / "2026-11-18_093015_other.npz").write_bytes(b"")   # another MetriDeck reserved it
    assert Library(tmp_path).list_captures() == []
    (tmp_path / "2026-11-18_093015_junk.npz").write_bytes(b"junk")
    assert [r.error is not None for r in Library(tmp_path).list_captures()] == [True]


def test_bare_npz_is_loaded_once_until_it_changes(tmp_path, monkeypatch):
    from metrideck.waveform import Capture
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="x", settings={})
    rec.sidecar.unlink()
    loads = []
    real = Capture.load
    monkeypatch.setattr(Capture, "load", staticmethod(lambda p: loads.append(p) or real(p)))
    for _ in range(3):
        assert lib.list_captures()[0].points == 4000
    assert len(loads) == 1


def _unlink_for_real(monkeypatch):
    monkeypatch.setattr(trash, "to_recycle_bin", lambda paths: [Path(p).unlink(missing_ok=True) for p in paths])


def test_delete_during_a_slow_add_analysis_leaves_no_orphan_sidecar(tmp_path, monkeypatch):
    import threading
    import time
    _unlink_for_real(monkeypatch)
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    reading = threading.Event()
    real_fresh = Library._fresh

    def slow_fresh(self, r):
        out = real_fresh(self, r)
        reading.set()
        time.sleep(0.4)                     # the analyse thread is between its exists() check and its write
        return out
    monkeypatch.setattr(Library, "_fresh", slow_fresh)
    result = []

    def analyse():
        try:
            lib.add_analysis(rec, {"kind": "fft"})
            result.append("ok")
        except FileNotFoundError:
            result.append("gone")
    t = threading.Thread(target=analyse)
    t.start()
    assert reading.wait(5)
    lib.delete(rec)                         # the user deletes the capture meanwhile
    t.join(5)
    assert result in (["ok"], ["gone"])
    assert not rec.npz.exists()
    assert not rec.sidecar.exists()
    assert list(tmp_path.glob("*")) == []


def test_add_analysis_after_a_delete_raises_and_writes_nothing(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    real_fresh = Library._fresh

    def fresh_then_deleted(self, r):
        out = real_fresh(self, r)
        # A file manager or sync client can delete files without taking MetriDeck's lock.
        r.npz.unlink()
        r.sidecar.unlink()
        return out
    monkeypatch.setattr(Library, "_fresh", fresh_then_deleted)
    with pytest.raises(FileNotFoundError):
        lib.add_analysis(rec, {"kind": "fft"})
    assert list(tmp_path.glob("*")) == []


# ---- atomic capture files -------------------------------------------------------------------

def test_the_capture_data_is_written_to_a_temporary_file_and_moved_into_place(tmp_path, monkeypatch):
    from metrideck.waveform import Capture

    lib = Library(tmp_path)
    seen = []
    real = Capture.save

    def save(self, path):
        seen.append(Path(path))
        real(self, path)
    monkeypatch.setattr(Capture, "save", save)
    rec = lib.save_capture(make_capture(), name="x", settings={})
    assert seen and seen[0] != rec.npz                  # not written into the reserved file
    assert seen[0].name.startswith(library.TMP_PREFIX)
    assert not seen[0].exists()                          # and moved into place
    assert rec.npz.exists() and rec.npz.stat().st_size > 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([rec.npz.name, rec.sidecar.name])


def test_a_half_written_capture_leaves_nothing_behind(tmp_path, monkeypatch):
    """The data is written to a temporary file: a crash (or a full disk) never leaves a broken capture."""
    from metrideck.waveform import Capture

    def boom(self, path):
        Path(path).write_bytes(b"PK\x03\x04 half written")
        raise OSError("disk full")
    monkeypatch.setattr(Capture, "save", boom)
    lib = Library(tmp_path)
    with pytest.raises(OSError, match="disk full"):
        lib.save_capture(make_capture(), name="x", settings={})
    assert list(tmp_path.iterdir()) == []
    assert lib.list_captures() == []


def test_a_capture_being_written_is_never_listed(tmp_path):
    """The temporary file of a capture in flight is not a capture of its own."""
    lib = Library(tmp_path)
    (tmp_path / f"{library.TMP_PREFIX}abc123.npz").write_bytes(b"half written")
    assert lib.list_captures() == []


# ---- a Capture all group: one sidecar entry, one separate manifest -------------------------------

GROUP = {"id": "0f2c1a5b7d3e4f60a1b2c3d4e5f60718", "started": "2026-11-18T09:30:00",
         "instruments": ["hantek", "fluke123"]}


def test_a_group_is_written_once_with_its_record(tmp_path):
    """The sidecar gets its group at the one and only save of the record; nothing else writes it."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="bench 1", settings={"a": "b"}, group=GROUP)
    assert rec.group == GROUP
    assert json.loads(rec.sidecar.read_text(encoding="utf-8"))["group"] == GROUP
    assert lib.list_captures()[0].group == GROUP              # read back from the sidecar, not from memory
    assert lib.group_manifest(GROUP["id"]) is None            # the bench has not finished, so there is none
    plain = lib.save_capture(make_capture(), name="alone", settings={})
    assert plain.group is None                                # every older capture stays as it was
    assert "group" not in json.loads(plain.sidecar.read_text(encoding="utf-8"))


def test_an_edited_grouped_record_keeps_its_group(tmp_path):
    """The bench never rewrites a record to say what happened to the group: the group survives an edit."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="bench 1", settings={}, group=GROUP)
    renamed, noted = lib.rename(rec, "renamed"), lib.set_notes(rec, "a note")
    assert renamed.group == GROUP and noted.group == GROUP
    assert json.loads(rec.sidecar.read_text(encoding="utf-8"))["group"] == GROUP


def test_the_group_manifest_is_one_file_written_atomically(tmp_path):
    """One manifest per group, beside the captures: the outcome of every instrument, records untouched."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="bench 1", settings={}, group=GROUP)
    manifest = dict(GROUP, finished="2026-11-18T09:30:20", captured={"hantek": rec.npz.name},
                    skipped={"fluke123": "meter busy: held by pytest"})
    path = lib.write_group_manifest(manifest)
    assert path == tmp_path / "groups" / f"{GROUP['id']}.json" and path.exists()
    assert json.loads(path.read_text(encoding="utf-8")) == manifest
    assert lib.group_manifest(GROUP["id"]) == manifest
    before = (rec.npz.read_bytes(), rec.sidecar.read_bytes())
    lib.write_group_manifest(dict(manifest, captured={}))     # rewriting the manifest changes nothing else
    assert (rec.npz.read_bytes(), rec.sidecar.read_bytes()) == before
    assert lib.group_manifest(GROUP["id"])["captured"] == {}
    assert not list((tmp_path / "groups").glob("*.tmp"))      # temp + os.replace: no leftovers
    assert lib.list_captures() == [rec]                       # the manifest folder is not a capture folder
    for wanted in ("not-a-group", "../outside", "", None):
        assert lib.group_manifest(wanted) is None             # never reads outside the groups folder


def test_grouped_save_sidecar_failure_keeps_npz_and_warns(tmp_path, monkeypatch):
    """F7: When NPZ publication succeeds and sidecar write fails for a grouped capture, the NPZ stays
    recoverable and the returned record carries a clear warning so the manifest can record it."""
    lib = Library(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(library, "_write_sidecar", boom)
    rec = lib.save_capture(make_capture(), name="bench 1", settings={"A": "on"}, group=GROUP)
    assert rec.npz.exists()
    assert rec.warning and "sidecar" in rec.warning.lower()
    recs = lib.list_captures()
    assert len(recs) == 1 and recs[0].npz == rec.npz and recs[0].error is None


def test_a_group_without_an_id_is_not_labelled_a_log():
    """The "not a bench's hex id" heuristic needs an id to look at. A legacy or damaged capture whose group
    is missing, empty or the wrong shape belongs to no log, and is never shown as "Log None"; a real log
    stem still is one, and a bench run's hex id still is not."""
    assert library.is_log_group(None) is False
    for damaged in ({}, {"id": None}, {"id": ""}, {"id": "   "}, {"id": 42},
                    {"started": "2026-11-18T09:30:00"}):
        assert library.is_log_group(damaged) is False, damaged
        assert library.group_mark(damaged) != "Log None", damaged
    assert library.group_mark(None) == ""
    assert library.group_mark({"id": None}) == "Capture all"

    stem = "2026-11-18_093015_Bench log"
    assert library.is_log_group({"id": stem}) is True
    assert library.group_mark({"id": stem}) == f"Log {stem}"
    assert library.is_log_group(GROUP) is False
    assert library.group_mark(GROUP) == "Capture all 09:30"


def test_the_group_of_a_test_run_is_not_labelled_a_log():
    """The folder of a run is named like the files of a log: the instant it started, then its name."""
    group = {"id": "2026-12-31_143000_5 V buck board_SN-001", "started": "2026-12-31T14:30:00+01:00", "run": "C:/runs/x"}
    assert library.is_log_group(group) is False
    assert library.group_mark(group) == "Test run 2026-12-31_143000_5 V buck board_SN-001"


def test_only_the_stem_a_log_names_its_files_by_is_labelled_a_log(tmp_path):
    """A group is a log's when its id has the shape the log writer gives its files - the instant the log
    started, then its name - so a stray word in a capture's group is not shown as a log, and a bench run's
    hex id stays a bench run's whatever it looks like."""
    from metrideck.datalog.writer import reserve_stem

    for stray in ("oops", "log", "capture", "???", "2026-11-18", "2026-11-18_0930", "2026-11-18_093015",
                  "093015_Bench log", "2026-11-18_093015_", "2026-1-18_093015_Bench log",
                  "2026-11-18 09:30:15 Bench log", "ffff_000000_deadbeef"):
        assert library.is_log_group({"id": stray}) is False, stray
        assert library.group_mark({"id": stray}) != f"Log {stray}", stray

    # What the log writer really names its files by - and the "_2" it falls back to when that name is taken -
    # is a log's. `TrendPlot` claims its stems the same way, so they are covered by these two.
    started = datetime(2026, 11, 18, 9, 30, 15)
    first, handle = reserve_stem(tmp_path, started, "Bench log")
    handle.close()
    second, handle2 = reserve_stem(tmp_path, started, "Bench log")
    handle2.close()
    assert (first, second) == ("2026-11-18_093015_Bench log", "2026-11-18_093015_Bench log_2")
    for stem in (first, second):
        assert library.is_log_group({"id": stem}) is True, stem
        assert library.group_mark({"id": stem}) == f"Log {stem}", stem


MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
UNKNOWN_OP = {"id": "M2", "expr": {"op": "fft3d", "args": [{"ch": 1}], "x": 1}}


def test_math_round_trip(tmp_path):
    lib = Library(tmp_path)
    lib.save_capture(make_capture(), name="with", settings={}, math=[MUL])
    lib.save_capture(make_capture(), name="without", settings={})
    recs = {r.name: r for r in lib.list_captures()}
    assert recs["with"].math == [MUL]
    assert recs["without"].math == []
    assert "math" not in json.loads(recs["without"].sidecar.read_text(encoding="utf-8"))


def test_set_math_keeps_unknown_op(tmp_path):
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", notes="n", settings={}, math=[MUL, UNKNOWN_OP])
    entry = {"tool": "stats", "channel": 1, "params": {}, "summary": {}}
    lib.add_analysis(rec, entry)
    new_mul = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    lib.set_math(rec, [new_mul, UNKNOWN_OP])
    raw = json.loads(rec.sidecar.read_text(encoding="utf-8"))
    assert raw["math"][0] == new_mul
    assert raw["math"][1] == UNKNOWN_OP
    assert (raw["name"], raw["notes"], raw["analyses"]) == ("a", "n", [entry])
    assert rec.math == [new_mul, UNKNOWN_OP]
    assert lib.list_captures()[0].math == [new_mul, UNKNOWN_OP]


def test_set_math_expected_math_is_a_compare_and_swap(tmp_path):
    """Review fix 2: `expected_math` is the list the caller edited from. When the math read fresh
    from the sidecar differs, nothing is written and MathChangedError says so; `None` keeps the
    replace-whatever-is-stored behaviour."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="cas", settings={}, math=[MUL])
    other = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}
    lib.set_math(rec, [other])                            # another edit lands first
    new = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    with pytest.raises(library.MathChangedError, match="changed on disk"):
        lib.set_math(rec, [new], expected_math=[MUL])     # edited from the list the disk no longer holds
    assert lib.list_captures()[0].math == [other]         # nothing was written
    lib.set_math(rec, [new], expected_math=[other])       # editing from what is stored now: it lands
    assert lib.list_captures()[0].math == [new]
    lib.set_math(rec, [MUL])                              # None: today's behaviour, no check
    assert lib.list_captures()[0].math == [MUL]


def test_set_math_tracks_expected_existence(tmp_path):
    """Final review C1 (ledger triage, library.py:481): with `expected_math`, a deleted sidecar is
    the empty list, not the caller's own stale record - the comparison must not pass on a deleted
    sidecar and must create none. And a capture with no sidecar, edited from [], lands."""
    lib = Library(tmp_path)
    lib.save_capture(make_capture(), name="gone", settings={}, math=[MUL])
    listed = lib.list_captures()[0]
    listed.sidecar.unlink()                               # the sidecar is deleted: the disk's math is [] now
    new = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    with pytest.raises(library.MathChangedError, match="changed on disk"):
        lib.set_math(listed, [new], expected_math=[MUL])  # edited from what the disk no longer holds
    assert not listed.sidecar.exists()                    # and no sidecar was created
    bare = lib.list_captures()[0]                         # the capture as the listing reads it now
    assert bare.math == []
    lib.set_math(bare, [MUL], expected_math=[])           # a bare capture edited from []: it lands
    assert lib.list_captures()[0].math == [MUL]


def test_the_bare_cache_does_not_share_its_lists(tmp_path):
    """Re-review round 2 (R-A6): the listing's bare cache must not share its mutable lists with the
    records it hands out - a write on one read must not advance the next read of the same bare .npz."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="bare", settings={}, math=[MUL])
    rec.sidecar.unlink()
    a, b = lib.list_captures()[0], lib.list_captures()[0]      # the same bare cache entry, two reads
    lib.set_math(a, [MUL], expected_math=[])
    assert b.math == []                                         # RED: the cache's list advanced in place
    assert lib.list_captures()[0].math == [MUL]                 # the disk's truth: the written sidecar


def test_a_rewrite_between_the_stamp_and_the_read_is_not_labelled_current(tmp_path, monkeypatch):
    """Review fix 2 (Critical): the sidecar stamp is taken BEFORE the bytes are read. A rewrite
    landing in that gap must not label the old bytes with the new file's stamp - the freshness
    check then rejects the old bytes (the safe direction) instead of accepting them as current."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="race", settings={}, math=[MUL])
    sub = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}, "label": "rewritten"}
    side = rec.sidecar
    real, raced = Path.read_bytes, []

    def race(self):
        if self == side and not raced:            # one rewrite, in the gap between stamp and read
            raced.append(1)
            old = real(self)                      # the bytes as they are before the rewrite lands
            raw = json.loads(old)
            raw["math"] = [sub]
            side.write_text(json.dumps(raw), encoding="utf-8")
            return old                            # the in-flight read still gets the old bytes
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", race)
    fresh = library.reload(rec)                   # stamped before the read; the rewrite lands in the gap
    assert raced == [1]
    assert fresh.math == [MUL]                    # the old bytes were parsed...
    assert not library.sidecar_current(fresh)     # ...but they are never labelled the disk's content
    again = library.reload_verified(fresh)        # the next read gets what the disk holds, verified
    assert again is not None and again.math == [sub]


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_a_listing_that_meets_a_write_reads_the_sidecar_again(tmp_path, monkeypatch, error):
    """An analysis is being saved: for a moment its sidecar cannot be opened. Listed without it, the capture would
    lose its name and analyses, and the Analyse tab would drop it and the result it is waiting for."""
    lib = Library(tmp_path)
    rec = lib.add_analysis(lib.save_capture(make_capture(), name="cap", settings={}), {"tool": "stats"})
    real, met = Path.read_bytes, []

    def read(self):
        if self == rec.sidecar and not met:
            met.append(1)
            raise error("being replaced")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read)
    (listed,) = lib.list_captures()
    assert met and listed.analyses == rec.analyses and library.sidecar_current(listed)


def test_save_with_math_stores_only_input_channels_in_npz(tmp_path):
    import numpy as np
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={}, math=[MUL])
    with np.load(rec.npz) as data:
        files = set(data.files)
    assert "ch1_volts" in files and "ch2_volts" in files
    assert not any("M1" in f or "math" in f for f in files)


def test_inferred_group_is_never_written_to_a_sidecar(tmp_path):
    """Every write path (notes, rename, analysis) leaves a record's display-only hint out of its sidecar."""
    lib = Library(tmp_path)
    rec = lib.save_capture(make_capture(), name="a", settings={})
    rec.hint_group = {"id": "0f2c1a5b7d3e4f60a1b2c3d4e5f60718", "started": "2026-11-18T09:30:00",
                      "instruments": ["hantek"]}
    rec = lib.set_notes(rec, "note")
    rec = lib.rename(rec, "b")
    assert rec.group is None
    assert "group" not in json.loads(rec.sidecar.read_text(encoding="utf-8"))


def test_atomic_write_text_retries_windows_sharing_violation(tmp_path, monkeypatch):
    """Transient WinError 5/32 during os.replace (e.g. concurrent CaptureLister read) is retried cleanly."""
    from metrideck import config as desk_config

    target = tmp_path / "sidecar.json"
    real_replace = os.replace
    calls = 0

    def flaky_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls < 3:
            err = PermissionError("sharing violation")
            err.winerror = 5
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(desk_config.os, "replace", flaky_replace)
    monkeypatch.setattr(desk_config.time, "sleep", lambda _s: None)
    desk_config.atomic_write_text(target, '{"ok": true}')
    assert calls == 3
    assert target.read_text(encoding="utf-8") == '{"ok": true}'
