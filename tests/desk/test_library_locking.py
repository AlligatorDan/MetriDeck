"""Library coordination across independent MetriDeck processes."""

import multiprocessing
from pathlib import Path

import pytest

from metrideck import _record_lock
from metrideck.records import trash
from metrideck.records.library import Library

from .conftest import make_capture


def _add_analysis_in_child(path, reading, finish):
    path = Path(path)
    library = Library(path.parent)
    record = library.open_external(path)
    read = library._fresh

    def pause_after_read(record):
        fresh = read(record)
        reading.set()
        if not finish.wait(10):
            raise TimeoutError("test did not release the waiting analysis")
        return fresh

    library._fresh = pause_after_read
    library.add_analysis(record, {"tool": "fft"})


@pytest.mark.parametrize("operation", ["rename", "delete"])
def test_another_process_waits_for_the_sidecar_transaction(tmp_path, monkeypatch, operation):
    library = Library(tmp_path)
    record = library.save_capture(make_capture(), name="before", settings={})
    monkeypatch.setattr(_record_lock, "WAIT_S", 0.05)
    monkeypatch.setattr(trash, "to_recycle_bin", lambda paths: [path.unlink() for path in paths])
    change = (lambda: library.rename(record, "after")) if operation == "rename" else (lambda: library.delete(record))

    ctx = multiprocessing.get_context("spawn")
    reading, finish = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_add_analysis_in_child, args=(str(record.npz), reading, finish))
    child.start()
    try:
        assert reading.wait(8), "child did not enter its sidecar edit"
        with pytest.raises(TimeoutError, match=r"locked.*try again"):
            change()
    finally:
        finish.set()
        child.join(10)
        if child.is_alive():
            child.terminate()
            child.join(5)
    assert child.exitcode == 0

    change()
    if operation == "rename":
        updated = library.open_external(record.npz)
        assert updated.name == "after"
        assert updated.analyses == [{"tool": "fft"}]
    else:
        assert not record.npz.exists() and not record.sidecar.exists()
        with pytest.raises(FileNotFoundError, match="no longer in the library"):
            library.set_notes(record, "stale edit")
        assert not record.sidecar.exists()


def test_stale_record_cannot_edit_or_delete_replacement(tmp_path, monkeypatch):
    def delete(paths):
        for i, path in enumerate(paths):
            path.rename(path.with_name(f"removed-{i}{path.suffix}"))

    monkeypatch.setattr(trash, "to_recycle_bin", delete)
    first, second = Library(tmp_path), Library(tmp_path)
    capture = make_capture()
    original = first.save_capture(capture, name="same", settings={})
    stale, = first.list_captures()
    second.delete(original)
    replacement = second.save_capture(capture, name="same", notes="replacement", settings={})
    assert replacement.npz == stale.npz
    with pytest.raises(OSError, match=r"changed on disk.*Reopen"):
        first.set_notes(stale, "stale edit")
    with pytest.raises(OSError, match=r"changed on disk.*Reopen"):
        first.delete(stale)
    assert second.open_external(replacement.npz).notes == "replacement"
