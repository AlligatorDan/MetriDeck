"""The `metrideck service` command: run the instrument service (single instance), or query / stop it."""
from __future__ import annotations

import argparse
import contextlib
import gc
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import SimpleQueue

from ..errors import DsoError, ServiceGone
from ..instruments.registry import HANTEK, InstrumentConfig, load_instruments
from .client import RemoteTransport
from .endpoint import instance_lock, process_alive, read_endpoint, service_dir, try_lock_file, unlock_file
from .launch import fetch_status, find_service, somebody_listens


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="metrideck service", description="The MetriDeck background instrument service.")
    p.add_argument("--fake", action="store_true",
                   help="serve a simulated scope and Fluke meter instead of the real instruments")
    p.add_argument("--idle-minutes", type=float, default=10.0, help="stop after this long with no clients")
    p.add_argument("--no-tray", action="store_true", help="run headless, without the tray icon")
    p.add_argument("--status", action="store_true", help="print the running service's status as JSON")
    p.add_argument("--stop", action="store_true", help="stop the running service")
    p.add_argument("--force", action="store_true", help="with --stop: even with clients connected, or "
                   "if a supply or load would stay on while I/O boards go safe")
    return p


def _status() -> int:
    ep = find_service()
    status = fetch_status(ep, protocol=2) if ep is not None else None
    if status is None:
        print("the scope service is not running", file=sys.stderr)
        return 1
    print(json.dumps(status))
    return 0


_PROGRAM_GOES_ON_S = 5.0           # a service that is over, in a process that is not: do not wait for that
_STOP_REPORT_AFTER_S = 5.0         # then say which meters the stopping service is still waiting for
_STARTUP_LOCK_WAIT_S = 60.0        # a starting service waits this long for a scan to finish
_SIGNAL_STOP_LIMIT_S = 90.0        # told to end by a signal, it does so after this long at the latest


def _process_waiter(pid: int) -> Callable[[float], bool] | None:
    """`exited(timeout_s)`: wait that long for process `pid` to end; True once it has.

    None if there is nothing to wait for: no such process, or it is this one (an in-process service). On
    Windows a kernel handle is opened before the process is told to stop so PID reuse cannot confuse it;
    on POSIX we poll `process_alive(pid)`."""
    if pid <= 0 or pid == os.getpid():
        return None
    if os.name != "nt":
        if not process_alive(pid):
            return None

        def posix_exited(timeout_s: float) -> bool:
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                if not process_alive(pid):
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(remaining, 0.05))

        return posix_exited
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x00100000, False, pid)          # SYNCHRONIZE
    if not handle:
        return None
    done = False

    def exited(timeout_s: float) -> bool:
        nonlocal done
        # anything but WAIT_TIMEOUT: it has ended, or it can no longer be waited for
        if not done and kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) != 0x102:
            done = True
            kernel32.CloseHandle(handle)
        return done

    return exited


def _over(directory: Path) -> bool:
    """No service is there, and none holds the lock that it keeps for as long as it is at work."""
    if read_endpoint(directory) is not None:
        return False
    try:
        with open(directory / "service.lock", "a+b") as lock:
            if not try_lock_file(lock):
                return False
            unlock_file(lock)
            return True
    except OSError:
        return False


def _wait_for_exit(exited: Callable[[float], bool], directory: Path) -> None:
    """Wait for the stopping service's process: it first lets each meter's transaction finish. In slices, so
    that Ctrl-C works."""
    report_at = time.monotonic() + _STOP_REPORT_AFTER_S
    named: set[str] = set()
    gone_at: float | None = None
    while not exited(0.2):
        # A service within another program, such as the demo: the service is over, the program goes on.
        if not _over(directory):
            gone_at = None
        elif gone_at is None:
            gone_at = time.monotonic()
        elif time.monotonic() - gone_at > _PROGRAM_GOES_ON_S:
            print("the service has stopped; the program it was in goes on", file=sys.stderr, flush=True)
            break
        if time.monotonic() < report_at:
            continue
        try:
            ports = json.loads((directory / "stopping.json").read_text(encoding="utf-8"))["ports"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for port in ports:
            if port not in named:
                named.add(port)
                print(f"waiting for the Fluke on {port} to finish\u2026", file=sys.stderr, flush=True)
    _report_unrestored(directory)


def _report_unrestored(directory: Path) -> None:
    """What the service that has just gone could not do: put a meter back to 1200 baud."""
    try:
        report = json.loads((directory / "stopping.json").read_text(encoding="utf-8"))["unrestored"]
        lines = [f"warning: the Fluke on {port}: {why}" for port, why in report.items()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    for line in lines:
        print(line, file=sys.stderr, flush=True)


def _stop(force: bool) -> int:
    ep = find_service()
    if ep is None:
        stuck = read_endpoint()
        if somebody_listens(stuck):
            print(f"the MetriDeck service (PID {stuck.pid}) is running but does not answer. If that does not change, "
                  "look at the instruments and end that process: it can switch nothing off then.", file=sys.stderr)
            return 1
        print("the scope service is not running", file=sys.stderr)
        return 1
    exited = _process_waiter(ep.pid)
    try:
        t = RemoteTransport.connect(ep, name="metrideck service --stop", kind="gui")
        try:
            if warning := t.shutdown(force):
                print(f"warning: {warning}", file=sys.stderr, flush=True)
        finally:
            t.close()
    except DsoError as e:
        if not isinstance(e, ServiceGone) or (still := find_service()) is not None and still.pid == ep.pid:
            print(str(e), file=sys.stderr)
            return 1
        print("the service was already being stopped", file=sys.stderr)
    if exited is not None:
        _wait_for_exit(exited, service_dir())
    return 0


def _run_tray(service, log) -> bool:
    """Run the Qt event loop with the tray icon until the service stops. False: no tray (PySide6 is missing, or there is
    something wrong with it), and the service goes on without."""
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
    try:
        tray = ServiceTray(service, app)
    except Exception:  # noqa: BLE001
        log.exception("running without the tray icon")
    else:
        return _run_with(tray, app, gc_timer, service)
    gc_timer.stop()
    gc.collect()                                    # (what there is of it, here)
    gc.enable()
    return False


def _run_with(tray, app, gc_timer, service) -> bool:
    from PySide6.QtCore import QTimer

    tray.stopped.connect(app.quit)
    if service.wait(0):                             # it ended while the icon was made: nobody was told of that, and
        QTimer.singleShot(0, app.quit)              # before the event loop runs there is nothing to quit
    try:
        app.exec()
    finally:
        gc_timer.stop()
        tray.close()
        service.stop()
    return True


def _fake_fluke190_model() -> str | None:
    """Which simulated Fluke 190 `--fake` also serves, from METRIDECK_FAKE_FLUKE190: `1` or `4` the
    four-channel Series II, `2` the two-channel one (ruling R5), `199c` (any case) the Fluke 199C, unset or
    empty none of them. The variable keeps its name from when the 190 was the only simulated extra meter.

    A 190 exists only like this: the instrument registry refuses the model (`MODELS[...].addable` is False), so
    the only way to meet one before the bench is a simulated slot on a simulated service, and the entry points
    find it in what that service reports rather than in the file. A 199C is addable, but this slot is the way a
    test or a bench session without one reaches its simulated meter."""
    value = os.environ.get("METRIDECK_FAKE_FLUKE190", "").strip()
    if not value:
        return None
    try:
        return {"1": "fluke190", "4": "fluke190", "2": "fluke190-2ch", "199c": "fluke199c"}[value.lower()]
    except KeyError:
        raise ValueError("METRIDECK_FAKE_FLUKE190 must be 1 or 4 (the four-channel Series II), 2 (the two-channel "
                         "one) or 199C (the Fluke 199C), or left unset for no simulated extra meter") from None


def _instruments(fake: bool) -> dict:
    """The instrument arguments of `ScopeService`. A real service has what the registry lists and rereads it
    when told to; a simulated one has the simulated scope and one simulated meter, whatever the registry says,
    plus a simulated Fluke 190 or 199C for whoever asks for one (`_fake_fluke190_model`)."""
    if fake:
        from ..instruments.fluke.sim123 import fake_link
        from ..instruments.fluke.sim190 import fake_link as fake_190_link
        from ..instruments.fluke.sim199c import fake_link as fake_199c_link
        from ..instruments.openlcr.fake import FakeLCRLink
        from .bare_port import open_no_port

        model = _fake_fluke190_model()
        instruments = [
            HANTEK,
            InstrumentConfig("fluke123", "fluke123", "FAKE"),
            InstrumentConfig("openlcr", "openlcr", "FAKELCR"),
        ]
        fakes = {"fluke123": fake_link, "openlcr": FakeLCRLink}
        if model:
            # its own port name, because a service gives two meters on one port one slot: nothing opens this
            # one, but it has to be able to exist beside the simulated 123
            instruments.append(InstrumentConfig(model, model, "FAKE199C" if model == "fluke199c" else "FAKE190"))
            # the simulated meter of that model: a 190 in the shape that model names, or the 199C
            fakes[model] = fake_199c_link if model == "fluke199c" else partial(fake_190_link, model=model)
        return {"instruments": instruments,
                # each slot gets the simulated meter of its own model, so a 190 slot is never answered with a
                # 123 (which is what every Fluke slot used to get)
                "open_fluke_link": lambda config: fakes[config.model](),
                "open_port": open_no_port}
    # strict on a reload: a file that cannot be read in full must not remove the meters in use
    return {"instruments": load_instruments(), "load_registry": partial(load_instruments, strict=True)}


def _stop_on_signals(service, started: threading.Event, log) -> Callable[[], None]:
    """SIGTERM (`kill`, a service manager, a shutdown) and SIGHUP (its terminal was closed) stop the service in order, as
    Ctrl+C does, instead of ending it at once with everything left on. One that comes before `started` waits for that.
    Returns what ends that.

    The handler only passes the signal on to a thread: an exception raised in it would be lost in a slot of Qt's, or end
    a clean-up that is under way when a second signal comes. (While Qt's event loop runs, it is carried out within a second:
    see `collect_garbage_on_gui_thread`.) A signal that is ignored stays so: that is what `nohup` is for."""
    asked: SimpleQueue[int] = SimpleQueue()     # (its `put` is safe in a signal handler, unlike an Event's `set`)
    before: dict = {}
    writing: list[threading.Thread] = []        # what is on its way to the log

    def over() -> None:
        for number, was in before.items():
            signal.signal(number, was)
        asked.put(0)
        for thread in writing:                  # the log closes next: say why the service ends, unless the disk hangs
            thread.join(1.0)

    if threading.current_thread() is not threading.main_thread():       # (no other may set handlers)
        return over
    threading.Thread(target=_stop_when_asked, args=(asked, service, started, log, writing),
                     name="service-signals", daemon=True).start()
    for name in ("SIGTERM", "SIGHUP"):                                  # (Windows has no SIGHUP)
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) == signal.SIG_DFL:
            before[number] = signal.signal(number, lambda signum, _frame: asked.put(signum))
    return over


def _stop_when_asked(asked: SimpleQueue, service, started: threading.Event, log, writing: list[threading.Thread]) -> None:
    """Whoever sends the signal expects the process to end, so it does, also if the clean-up hangs. The log, whose disk may
    be what hangs, holds up neither."""
    def say(write: Callable[..., None], *what) -> threading.Thread:
        thread = threading.Thread(target=write, args=what, name="service-signal-log", daemon=True)
        writing.append(thread)
        thread.start()
        return thread

    def stop() -> None:
        started.wait()
        service.stop()

    signum = asked.get()
    if not signum:
        return
    say(log.info, "%s: stopping", signal.Signals(signum).name)      # (first, so that `over` knows of it once it has stopped)
    threading.Thread(target=stop, name="service-signal-stop", daemon=True).start()
    if not service.wait(_SIGNAL_STOP_LIMIT_S):
        say(log.error, "the service could not stop within %g s and ends now: what was not switched off may still be on",
            _SIGNAL_STOP_LIMIT_S).join(1.0)
        os._exit(128 + signum)


def _run(args: argparse.Namespace) -> int:
    from .server import ScopeService

    directory = service_dir()
    handler = RotatingFileHandler(directory / "service.log", maxBytes=1_000_000, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    log = logging.getLogger("metrideck.service")
    lock = open(directory / "service.lock", "a+b")
    acquired = False
    signals_over: Callable[[], None] = lambda: None  # noqa: E731
    try:
        # the old instance may still be shutting down: retry for a while unless it is demonstrably serving
        deadline = time.monotonic() + 5.0
        while True:
            if try_lock_file(lock):
                acquired = True
                break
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
        service, started = None, threading.Event()
        try:
            # From the reading of the instrument list until the endpoint is published, a scan cannot tell
            # which ports this service will own: it is kept out. A simulated service owns none.
            with (contextlib.nullcontext() if args.fake
                  else instance_lock(directory, wait_s=_STARTUP_LOCK_WAIT_S)):
                service = ScopeService(factory, idle_s=args.idle_minutes * 60, endpoint_dir=directory,
                                       **_instruments(args.fake))
                signals_over = _stop_on_signals(service, started, log)
                service.start()
                started.set()
        except KeyboardInterrupt:
            if service is not None:
                service.stop()
            return 0
        except Exception:  # noqa: BLE001
            log.exception("service failed to start")
            return 1
        try:
            log.info("service started")
            if args.no_tray or not _run_tray(service, log):
                while not service.wait(0.5):   # in slices: an untimed Event.wait ignores Ctrl-C on Windows
                    pass
        except KeyboardInterrupt:
            service.stop()
        return 0
    finally:
        signals_over()
        if acquired:
            with contextlib.suppress(OSError):
                unlock_file(lock)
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
