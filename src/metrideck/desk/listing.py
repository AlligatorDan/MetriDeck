"""CaptureLister: Library.list_captures off the GUI thread, shared by the tabs, refreshes coalesced."""
from __future__ import annotations

import logging
import time

from PySide6.QtCore import QCoreApplication, QObject, QRunnable, QThreadPool, Signal

from ..records.library import Library, capture_fingerprint

log = logging.getLogger("metrideck.desk")


_FINGERPRINTS: dict[tuple, str] = {}                       # (path, size, mtime_ns) -> fingerprint


def _fingerprint(rec) -> str | None:
    """The record's fingerprint, read once per file version: a refresh does not reread an unchanged file."""
    try:
        st = rec.npz.stat()
    except OSError:
        return None
    key = (str(rec.npz), st.st_size, st.st_mtime_ns, rec.created.isoformat())
    fp = _FINGERPRINTS.get(key)
    if fp is None:
        fp = capture_fingerprint(rec.npz, rec.created)
        if fp is not None:
            if len(_FINGERPRINTS) > 4096:
                _FINGERPRINTS.clear()
            _FINGERPRINTS[key] = fp
    return fp


class _Done(QObject):
    done = Signal(object, object, object)                   # records | None, group notes, task


def _group_notes(library: Library, records: list) -> dict:
    """The outcome of every Capture all these records belong to: group id -> its manifest, or None when it
    was never written (or cannot be read). Bare NPZ rows whose sidecar failed are matched to manifests by
    captured filename so warnings survive a restart. Read here, with the records: a manifest is a file, and
    the GUI thread must not be reading files while it fills a table."""
    notes: dict[str, dict | None] = {}
    has_bare = False
    for rec in records:
        group = getattr(rec, "group", None)
        if group is None:
            has_bare = True
            continue
        ident = str(group.get("id"))
        if ident not in notes:
            notes[ident] = library.group_manifest(ident)
    if has_bare:
        # A bare NPZ is matched to a Capture all only as a display hint (`hint_group`, never saved). An entry
        # with a fingerprint matches only a file with that fingerprint, which is computed only for a record
        # that could be it (its name or its capture instant is in the manifest), and cached by file version.
        # An entry without one (an older manifest) matches by filename: a hint, nothing more.
        by_fp: dict[str, dict] = {}
        by_filename: dict[str, dict] = {}
        fp_names: set[str] = set()
        fp_instants: set[str] = set()
        for gid, manifest in library.list_group_manifests().items():
            notes.setdefault(gid, manifest)
            captured = manifest.get("captured")
            if not isinstance(captured, dict):
                continue
            prints = manifest.get("captured_fp") or {}
            group_info = {
                "id": str(manifest.get("id") or gid),
                "started": str(manifest.get("started") or ""),
                "instruments": list(manifest.get("instruments") or []),
            }
            for ident, filename in captured.items():
                if ident in prints:                         # identity expected: only an equal fingerprint
                    fp = prints[ident]
                    fp_names.add(str(filename))
                    if isinstance(fp, str) and fp:
                        by_fp[fp] = group_info
                        parts = fp.split("|")
                        if len(parts) == 3:
                            fp_instants.add(parts[1])       # null (unknown) matches nothing
                elif isinstance(filename, str) and filename:
                    by_filename[filename] = group_info      # legacy entry: a name hint only
        for rec in records:
            if getattr(rec, "group", None) is not None:
                continue
            matched = None
            if rec.npz.name in fp_names or rec.created.isoformat() in fp_instants:
                matched = by_fp.get(_fingerprint(rec) or "")        # unreadable: matches nothing
            if matched is None:                                     # legacy entries stand on their own
                matched = by_filename.get(rec.npz.name)
            if matched is not None:
                rec.hint_group = dict(matched)
    return notes


class _ListTask(QRunnable):
    def __init__(self, library: Library) -> None:
        super().__init__()
        self.library = library
        self.signals = _Done()

    def run(self) -> None:
        records = notes = None
        try:
            records = self.library.list_captures()
            notes = _group_notes(self.library, records)
        except Exception:  # noqa: BLE001 - an unreadable folder lists as empty
            log.exception("listing the captures failed")
        self.signals.done.emit(records, notes, self)


class CaptureLister(QObject):
    """Lists the library on a background thread (a bare npz is loaded in full; OneDrive folders can be slow).

    `refresh()` never blocks. Refreshes asked for while a listing runs are coalesced into one more listing
    after it (its result, possibly stale, is dropped). Every tab that shows captures connects to `listed`;
    `group_notes` comes with the same listing, so showing a Capture all's outcome reads nothing either."""

    listed = Signal(list)                               # list[CaptureRecord], newest first

    def __init__(self, library: Library, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.library = library
        self.records: list | None = None                # the latest listing (None before the first)
        self.group_notes: dict[str, dict | None] = {}    # group id -> that run's outcome, from the listing
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._task: _ListTask | None = None             # kept alive until it reports
        self._again = False
        self._over = False                              # shut down: nothing is listed any more

    def refresh(self) -> None:
        if self._over:
            return                                      # nobody would wait for it, and it could keep the program alive
        if self._task is not None:
            self._again = True
            return
        self._again = False
        task = self._task = _ListTask(self.library)
        task.signals.done.connect(self._on_done)
        self._pool.start(task)

    def busy(self) -> bool:
        return self._task is not None

    def _on_done(self, records, notes, task) -> None:
        if task is not self._task:
            return
        self._task = None
        if self._again:
            self.refresh()
            return
        self.records = list(records or [])
        self.group_notes = dict(notes or {})
        self.listed.emit(self.records)

    def wait(self, timeout_ms: int = 30_000) -> bool:
        """Block until no listing is pending and the last result was delivered (tests, closing)."""
        deadline = time.monotonic() + timeout_ms / 1000
        while self._task is not None:
            if time.monotonic() > deadline:
                return False
            self._pool.waitForDone(20)
            QCoreApplication.processEvents()
        return True

    def shutdown(self) -> None:
        self._over = True
        self._pool.waitForDone(30_000)
