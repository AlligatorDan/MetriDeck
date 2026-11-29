"""The `freescope-service` command: run the scope service (single instance), or query / stop it."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from logging.handlers import RotatingFileHandler

from ..errors import DsoError
from .client import RemoteTransport
from .endpoint import service_dir
from .launch import fetch_status, find_service


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="freescope-service", description="The Hantek DSO2000 scope service.")
    p.add_argument("--fake", action="store_true", help="serve a simulated scope instead of USB")
    p.add_argument("--idle-minutes", type=float, default=10.0, help="stop after this long with no clients")
    p.add_argument("--no-tray", action="store_true", help="run headless, without the tray icon")
    p.add_argument("--status", action="store_true", help="print the running service's status as JSON")
    p.add_argument("--stop", action="store_true", help="stop the running service")
    p.add_argument("--force", action="store_true", help="with --stop: even with clients connected")
    return p


def _status() -> int:
    ep = find_service()
    status = fetch_status(ep) if ep is not None else None
    if status is None:
        print("the scope service is not running", file=sys.stderr)
        return 1
    print(json.dumps(status))
    return 0


def _stop(force: bool) -> int:
    ep = find_service()
    if ep is None:
        print("the scope service is not running", file=sys.stderr)
        return 1
    try:
        t = RemoteTransport.connect(ep, name="freescope-service --stop", kind="gui")
        try:
            t.shutdown(force)
        finally:
            t.close()
    except DsoError as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


def _run_tray(service, log) -> bool:
    """Run the Qt event loop with the tray icon until the service stops. False: no tray (PySide6 missing)."""
    try:
        from PySide6.QtWidgets import QApplication

        from ..qt_gc import collect_garbage_on_gui_thread
        from .tray import ServiceTray
    except ImportError:
        log.info("PySide6 not installed: running without the tray icon")
        return False
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    gc_timer = collect_garbage_on_gui_thread(app)   # Qt objects are only destroyed on this (the GUI) thread
    tray = ServiceTray(service, app)
    tray.stopped.connect(app.quit)
    try:
        app.exec()
    finally:
        gc_timer.stop()
        tray.close()
        service.stop()
    return True


def _run(args: argparse.Namespace) -> int:
    import msvcrt

    from .server import ScopeService

    directory = service_dir()
    handler = RotatingFileHandler(directory / "service.log", maxBytes=1_000_000, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    log = logging.getLogger("freescope.service")
    lock = open(directory / "service.lock", "a+b")
    try:
        # the old instance may still be shutting down: retry for a while unless it is demonstrably serving
        deadline = time.monotonic() + 5.0
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if find_service(directory) is not None or time.monotonic() >= deadline:
                    log.info("already running")
                    return 0
                time.sleep(0.1)
        if args.fake:
            from ..fake import FakeTransport
            shared = FakeTransport()
            factory = lambda resource, timeout_ms: shared  # noqa: E731
        else:
            from ..transport import VisaTransport
            factory = VisaTransport.open
        try:
            service = ScopeService(factory, idle_s=args.idle_minutes * 60, endpoint_dir=directory)
            service.start()
        except Exception:  # noqa: BLE001
            log.exception("service failed to start")
            return 1
        log.info("service started")
        try:
            if args.no_tray or not _run_tray(service, log):
                while not service.wait(0.5):   # in slices: an untimed Event.wait ignores Ctrl-C on Windows
                    pass
        except KeyboardInterrupt:
            service.stop()
        return 0
    finally:
        lock.close()
        root.removeHandler(handler)
        handler.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.status:
        return _status()
    if args.stop:
        return _stop(args.force)
    return _run(args)


def main_entry() -> None:
    sys.exit(main())
