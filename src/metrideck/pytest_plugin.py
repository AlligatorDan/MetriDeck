"""pytest plugin: a `scope` fixture for board tests, and `instrument()` for tests that use a meter.

- `metrideck_session` (session scope): one connection for the whole run.
- `scope` (function scope): the same connection, with every setting restored after each test.
- `instrument` (function scope): `instrument("fluke123")` is the configured meter of that id, connected through
  the scope service when first asked for and kept for the whole run; `instrument("hantek")` is `scope`. A run
  that only asks for meters never opens the scope. A meter's settings are not restored. An I/O board is connected once
  as well, and every output is back at its safe value after each test; if one is not, that test fails (one that cannot
  report itself is a warning).
- Options: --metrideck-fake (simulated scope, and every `run_plan` on simulators), --metrideck-resource, --metrideck-artifacts DIR (default metrideck-artifacts),
  --metrideck-direct (open the scope's USB itself, bypassing the scope service; meters still go through it),
  --metrideck-wait-scope S (give up waiting for another program's turn on the scope or a meter after S seconds;
  default: wait indefinitely).
- The scope and the meters are shared through the scope service; if MetriDeck overrides this run, it stops cleanly
  (interrupted, not failed).
- When a test using `scope` fails, its last capture (or a fresh one, if it took none) is saved to
  DIR/<test id>.npz, plus a .png when matplotlib is installed.
"""
from __future__ import annotations

import hashlib
import re
import warnings
from contextlib import ExitStack
from pathlib import Path

import pytest

from .auxio.driver import IoDriver, open_io_driver
from .drivers.loader import REGISTRY
from .errors import DsoError, Preempted, SafeStateError
from .instruments.fluke import Fluke123
from .instruments.models import MODELS
from .instruments.openlcr import OpenLCR
from .instruments.registry import HANTEK, find_instrument
from .scope import Scope


def pytest_addoption(parser):
    g = parser.getgroup("metrideck", "MetriDeck bench instruments (oscilloscope and meters)")
    g.addoption("--metrideck-fake", action="store_true", help="use simulated instruments instead of hardware, also in every run_plan")
    g.addoption("--metrideck-resource", default=None, help="VISA resource string of the scope")
    g.addoption("--metrideck-direct", action="store_true",
                help="open the scope over USB directly, not through the scope service")
    g.addoption("--metrideck-wait-scope", type=float, default=None, metavar="S",
                help="seconds to wait for another program to finish with the scope or a meter "
                     "(default: forever)")
    g.addoption("--metrideck-artifacts", default="metrideck-artifacts", help="where to save captures of failed tests")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"_metrideck_rep_{rep.when}", rep)


class _RunState:
    """Run-wide pre-emption flags, kept per pytest config (a pytester run inside a run gets its own)."""
    def __init__(self) -> None:
        self.stopped = False             # a hook already ended the run with pytest.exit
        self.late: str | None = None     # a pre-emption seen while restoring a test's settings


_RUN = pytest.StashKey[_RunState]()


def _run(config) -> _RunState:
    state = config.stash.get(_RUN, None)
    if state is None:
        state = config.stash[_RUN] = _RunState()
    return state


def pytest_configure(config):
    """Under --metrideck-fake no plan gets to a real instrument, whatever a test says."""
    if config.getoption("--metrideck-fake"):
        from .runner import api

        before, api.only_simulated = api.only_simulated, True
        config.add_cleanup(lambda: setattr(api, "only_simulated", before))


def pytest_sessionstart(session):
    session.config.stash[_RUN] = _RunState()


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session, exitstatus):
    """A pre-emption seen only while the last test's settings were restored still ends the run as interrupted."""
    result = yield
    run = _run(session.config)
    if run.late and not run.stopped:
        session.exitstatus = pytest.ExitCode.INTERRUPTED
        tr = session.config.pluginmanager.get_plugin("terminalreporter")
        text = f"{run.late} - remaining tests not run"
        if tr is not None:
            tr.write_line(text)
    return result


def _stop_if_preempted(config):
    """Wrapper body shared by the runtest hooks: MetriDeck took the scope, so end the run cleanly."""
    try:
        return (yield)
    except Preempted as e:
        _run(config).stopped = True
        pytest.exit(f"{e} - remaining tests not run", returncode=pytest.ExitCode.INTERRUPTED)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    run = _run(item.config)
    if run.late and not run.stopped:
        # the previous test's restore found the scope taken: don't start another test
        run.stopped = True
        pytest.exit(f"{run.late} - remaining tests not run", returncode=pytest.ExitCode.INTERRUPTED)
    return (yield from _stop_if_preempted(item.config))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    return (yield from _stop_if_preempted(item.config))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    return (yield from _stop_if_preempted(item.config))


def _waiting_notice(config, what: str = "the scope"):
    def on_wait(holder):
        tr = config.pluginmanager.get_plugin("terminalreporter")
        text = (f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with {what}…"
                if holder else f"waiting for {what}…")
        if tr is not None:
            tr.write_line(text)
        else:
            print(text)
    return on_wait


@pytest.fixture(scope="session")
def metrideck_session(request):
    cfg = request.config
    s = Scope.open(cfg.getoption("--metrideck-resource"), fake=cfg.getoption("--metrideck-fake"),
                   direct=cfg.getoption("--metrideck-direct"), kind="client", name="pytest",
                   wait_s=cfg.getoption("--metrideck-wait-scope"), on_wait=_waiting_notice(cfg))
    yield s
    s.close()


def _failed(item) -> bool:
    return any(getattr(getattr(item, f"_metrideck_rep_{w}", None), "failed", False) for w in ("setup", "call"))


def _file_stem(nodeid: str) -> str:
    """The test's id as a file name. Two ids can look alike in one ("[+5]" and "[5]"), so such a name also gets a mark."""
    stem = re.sub(r"[^\w.-]+", "_", nodeid).strip("_")
    values = nodeid.partition("[")[2].removesuffix("]")
    if re.fullmatch(r"([a-z0-9.-][a-z0-9_.-]*)?", values):
        return stem
    return f"{stem}_{hashlib.sha256(nodeid.encode()).hexdigest()[:6]}"


def _save_evidence(scope: Scope, item, outdir: Path) -> list[Path]:
    cap = scope.last_capture
    if cap is None:
        try:
            cap = scope.capture(timeout_s=2.0)
        except Exception:  # noqa: BLE001 - evidence is best-effort
            return []
    outdir.mkdir(parents=True, exist_ok=True)
    stem = _file_stem(item.nodeid)
    saved = [outdir / f"{stem}.npz"]
    cap.save(saved[0])
    try:
        cap.plot(outdir / f"{stem}.png")
        saved.append(outdir / f"{stem}.png")
    except ImportError:
        pass
    return saved


@pytest.fixture
def scope(metrideck_session: Scope, request):
    metrideck_session.last_capture = None
    metrideck_session.not_restored = []
    stack = ExitStack()
    # before the yield a Preempted propagates: the setup hook stops the run (a fixture that swallowed it
    # would not yield, and pytest would error every remaining test)
    stack.enter_context(metrideck_session.preserved())
    yield metrideck_session
    try:
        with stack:
            if _failed(request.node):
                outdir = Path(request.config.getoption("--metrideck-artifacts"))
                if not outdir.is_absolute():
                    outdir = Path(request.config.invocation_params.dir) / outdir
                for p in _save_evidence(metrideck_session, request.node, outdir):
                    request.node.add_report_section("teardown", "metrideck", f"MetriDeck: saved capture {p}")
                    print(f"MetriDeck: saved capture {p}")
        if left := metrideck_session.not_restored:
            pytest.fail("the scope did not take back every setting after this test, so the next one starts with another: "
                        + "; ".join(f"{key} should be {want}, and is {got}" for key, want, got in left), pytrace=False)
    except Preempted as e:
        # MetriDeck took the scope: nothing left to restore or save; the next test's setup (or
        # sessionfinish, after the last test) stops the run
        _run(request.config).late = str(e)


@pytest.fixture(scope="session")
def _metrideck_meters():
    """The meters this run has connected to, by id; all are closed when the run ends."""
    meters: dict[str, Fluke123 | OpenLCR] = {}
    with ExitStack() as closing:
        yield meters, closing


def _open_board(ident: str, fake: bool) -> IoDriver | None:
    """The I/O board of that name, or None if it is something else."""
    entry = find_instrument(ident)
    registration = REGISTRY.get(ident if entry is None else entry.model)
    if registration is None or registration.io is None:
        return None
    if entry is None:
        return open_io_driver(registration.io, fake=fake, name="pytest")
    return open_io_driver(registration.io, entry.port or entry.address, fake=fake, options=entry.options_dict,
                          instrument_id=ident, name="pytest")


def _not_simulated() -> set[str]:
    """The models that `instrument()` could only answer with a simulated meter of another kind."""
    return {*MODELS, *REGISTRY.all()} - {"fluke123", HANTEK.model, "openlcr"}


def _make_board_safe(board: IoDriver) -> tuple[bool, SafeStateError | None]:
    """After a test: every output at its safe value, if a test has changed anything; only looking at a board switches
    nothing. Whether the next test can use the same connection (not if another program has taken the board, or the
    connection is gone), and what is not safe, or cannot be told any more."""
    try:
        view = board.status(refresh=False)
        if board.has_changed and view.controller in (None, board.session):      # (not what another program does)
            moved = {o.channel for o in view.outputs if o.asked not in (None, o.safe)}
            unsure = [r.channel for r in board.all_safe() if r.outcome == "unconfirmed" and r.channel in moved]
            if unsure:
                warnings.warn(f"{board.instrument_id}: {', '.join(unsure)} cannot report itself: it was told its safe value, "
                              "and whether it is there, only a look at it can tell", stacklevel=2)
    except SafeStateError as exc:
        return True, exc
    except DsoError as exc:
        if not board.has_changed:                           # it was only looked at
            return False, None
        return False, SafeStateError(f"{board.instrument_id}: its outputs may not be at their safe values: {exc}", [])
    return view.controller == board.session or not board.has_changed, None


@pytest.fixture(scope="session")
def _metrideck_boards():
    """The I/O boards this run has connected to, by id; all are closed when the run ends."""
    boards: dict[str, IoDriver] = {}
    with ExitStack() as closing:
        yield boards, closing


@pytest.fixture
def instrument(request, _metrideck_meters, _metrideck_boards):
    """`instrument(id)`: "hantek" is the `scope` fixture; OpenLCR ids return `OpenLCR`, those of an I/O board `IoDriver`;
    others return `Fluke123`."""
    config = request.config
    meters, closing = _metrideck_meters
    boards, closing_boards = _metrideck_boards
    used: set[str] = set()

    def _is_openlcr(ident: str) -> bool:
        if ident == "openlcr":
            return True
        entry = find_instrument(ident)
        return entry is not None and entry.model == "openlcr"

    def factory(id: str) -> Fluke123 | OpenLCR | Scope | IoDriver:  # noqa: A002
        if id == HANTEK.id:
            return request.getfixturevalue("scope")     # only now: a meter-only test never opens the scope
        if id not in boards and id not in meters:
            board = _open_board(id, config.getoption("--metrideck-fake"))
            if board is not None:
                boards[id] = closing_boards.enter_context(board)
        if id in boards:
            used.add(id)
            return boards[id]
        if id not in meters:
            fake = config.getoption("--metrideck-fake")
            if _is_openlcr(id):
                meters[id] = closing.enter_context(OpenLCR.connect(
                    id, fake=fake, name="pytest",
                    wait_s=config.getoption("--metrideck-wait-scope"),
                    on_wait=_waiting_notice(config, f"the LCR meter ({id})")))
            else:
                entry = find_instrument(id)
                if fake and entry is None and id not in {*MODELS, *REGISTRY.all()}:
                    raise pytest.UsageError(f"no instrument is called {id!r}. With --metrideck-fake it needs an entry in the "
                                            "instrument list as well, or the name of a model such as 'fluke123' or 'openlcr'")
                if fake and (entry.model if entry is not None else id) in _not_simulated():
                    raise pytest.UsageError(f"--metrideck-fake has no simulated {entry.model if entry else id} for "
                                            f"instrument({id!r}); a simulated Fluke 123 would answer for it")
                meters[id] = closing.enter_context(Fluke123.connect(
                    id, fake=fake, name="pytest",
                    wait_s=config.getoption("--metrideck-wait-scope"),
                    on_wait=_waiting_notice(config, f"the meter ({id})")))
        return meters[id]

    yield factory
    failed = []
    for ident in sorted(used):
        usable, not_safe = _make_board_safe(boards[ident])
        if not usable:
            del boards[ident]
        if not_safe is not None:
            failed.append(not_safe)
    for meter in list(meters.values()):
        # A meter has nothing to restore, so ask whether it was taken, as the scope's restore would find out.
        # Taking one more hold sends nothing to the meter.
        try:
            with meter.hold():
                pass
        except Preempted as e:
            _run(config).late = str(e)
        except DsoError:
            pass            # the connection is gone (the test saw why, or closed it): nothing to find out
    if len(failed) > 1:
        raise SafeStateError("; ".join(map(str, failed)), [r for one in failed for r in one.results])
    if failed:
        raise failed[0]
