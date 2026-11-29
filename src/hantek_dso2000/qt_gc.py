"""Garbage collection for Qt applications (importable without PySide6: Qt is imported when it is used)."""
from __future__ import annotations

import gc


def collect_garbage_on_gui_thread(app, interval_ms: int = 1000):
    """Turn off automatic garbage collection and collect on a GUI-thread timer instead.

    Python's cyclic GC runs on whichever thread happens to allocate. The apps have worker, service-event and
    thread-pool threads; if one of them collects a cycle holding a QObject, the QObject is destroyed off the
    GUI thread: a crash, or a deadlock between the GIL and Qt's signal-slot lock (seen in the tests).
    Returns the QTimer (parented to `app`); call from the GUI thread."""
    from PySide6.QtCore import QTimer

    gc.disable()
    t0, t1, t2 = gc.get_threshold()

    def collect() -> None:
        c0, c1, c2 = gc.get_count()
        if c0 > t0:
            gc.collect(2 if c2 > t2 else 1 if c1 > t1 else 0)
    timer = QTimer(app)
    timer.timeout.connect(collect)
    timer.start(interval_ms)
    return timer
