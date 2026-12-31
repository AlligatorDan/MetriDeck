"""One launcher for MetriDeck: starts the scope service (in the background) and opens the window.

The window opens at once; the service comes up a moment later and the status bar turns green when it
answers. If it is already running, nothing is started twice. Run with pythonw (no console window):
`pythonw -m metrideck.desk.launch`, or double-click `launch_metrideck.pyw` in the repository.
"""
from __future__ import annotations

import logging
import sys
import threading
from contextlib import nullcontext
from pathlib import Path

ICON = Path(__file__).with_name("metrideck.ico")     # packaged with the wheel, the sdist and the Windows bundle
log = logging.getLogger(__name__)


def apply_app_icon(app) -> None:
    """Give every window of `app` the MetriDeck icon (all its sizes, 16 to 256 px): the desktop app's windows and
    the scope service's tray dialogs. Missing (a broken install): Qt's default icon stays."""
    if ICON.exists():
        from PySide6.QtGui import QIcon
        app.setWindowIcon(QIcon(str(ICON)))


def _start_service() -> None:
    try:
        from ..service.launch import ensure_service
        ensure_service()
    except Exception as e:  # noqa: BLE001 - the window still opens and shows why the scope isn't there
        log.warning("could not start the scope service: %s", e)


def main(argv=None) -> int:
    import argparse
    import importlib.util

    parser = argparse.ArgumentParser(description="Launch MetriDeck")
    parser.add_argument("--demo", action="store_true", help="use an isolated simulated scope")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv[1:]))
    if importlib.util.find_spec("PySide6") is None or importlib.util.find_spec("pyqtgraph") is None:
        print('error: the desktop app requires GUI dependencies. Install with: pip install "metrideck[gui]"',
              file=sys.stderr)
        return 2
    if args.demo:
        from . import demo
    from ..config import DeskConfig
    session = demo.session() if args.demo else nullcontext(DeskConfig.load())
    with session as config:
        if not args.demo:
            threading.Thread(target=_start_service, name="start-scope-service", daemon=True).start()
        return _show_window(config, is_demo=args.demo)


def _show_window(config, *, is_demo: bool) -> int:
    from PySide6.QtWidgets import QApplication

    from ..qt_gc import collect_garbage_on_gui_thread
    from .window import MainWindow
    app = QApplication([sys.argv[0]])
    app._gc_timer = collect_garbage_on_gui_thread(app)
    apply_app_icon(app)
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
