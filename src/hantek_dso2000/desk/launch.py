"""One launcher for Scope Desk: starts the scope service (in the background) and opens the window.

The window opens at once; the service comes up a moment later and the status bar turns green when it
answers. If it is already running, nothing is started twice. Run with pythonw (no console window):
`pythonw -m hantek_dso2000.desk.launch`, or double-click `launch_scope_desk.pyw` in the repository.
"""
from __future__ import annotations

import logging
import sys
import threading
from contextlib import nullcontext
from pathlib import Path

ICON = Path(__file__).with_name("scope_desk.ico")
log = logging.getLogger(__name__)


def _start_service() -> None:
    try:
        from ..service.launch import ensure_service
        ensure_service()
    except Exception as e:  # noqa: BLE001 - the window still opens and shows why the scope isn't there
        log.warning("could not start the scope service: %s", e)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Launch Scope Desk")
    parser.add_argument("--demo", action="store_true", help="use an isolated simulated scope")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv[1:]))
    if args.demo:
        from . import demo
    from .config import DeskConfig
    session = demo.session() if args.demo else nullcontext(DeskConfig.load())
    with session as config:
        if not args.demo:
            threading.Thread(target=_start_service, name="start-scope-service", daemon=True).start()
        return _show_window(config, is_demo=args.demo)


def _show_window(config, *, is_demo: bool) -> int:
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from ..qt_gc import collect_garbage_on_gui_thread
    from .window import MainWindow
    app = QApplication([sys.argv[0]])
    app._gc_timer = collect_garbage_on_gui_thread(app)
    if ICON.exists():
        app.setWindowIcon(QIcon(str(ICON)))
    win = MainWindow(config)
    if is_demo:
        from . import demo
        demo.install_controls(win)
    win.fit_to_screen()
    win.show()
    return app.exec()


def main_entry() -> None:
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
