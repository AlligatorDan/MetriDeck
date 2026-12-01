"""`freescope-cli fluke ...`: a Fluke 123 ScopeMeter, driven directly on its serial port.

Exit codes as for the rest of `freescope-cli`: 0 ok, 2 error (meter, port, file or arguments), 130
interrupted. The meter is closed, back at 1200 baud, before any error is reported.
"""
from __future__ import annotations

import contextlib
import csv
import errno
import functools
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import click
import numpy as np

from .errors import DsoError, ProtocolError
from .instruments.fluke import Fluke123, TrendRecord
from .instruments.fluke.f123 import READING_FIELDS
from .units import format_eng
from .waveform import Capture

log = logging.getLogger(__name__)

_PORT_ENV = "FREESCOPE_FLUKE_PORT"
_FAKE_MODE_ENV = "FREESCOPE_FLUKE_FAKE_MODE"
_FAKE_MODES = ("scope", "trend", "roll")
_INPUT_NAMES = {1: "A", 2: "B"}                 # capture channel -> meter input
_TREND_STATISTICS = tuple(name for name in READING_FIELDS if not name.endswith((".main", ".sub")))
_CLEAR_MEMORY_WARNING = ("clear-memory erases all of the meter's memories (what is stored on the meter, such "
                         "as saved setups). This cannot be undone. Nothing was sent; add --yes to go ahead.")


def _emit(ctx: click.Context, data: dict, human: str) -> None:
    from .cli import _emit as emit              # cli imports this module to register the group
    # A TrendPlot of resistance is in ohms, and a Windows pipe (cp1252) has no ohm sign: it must not turn
    # a finished download into an error. (--json is ASCII already.)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        human.encode(encoding)
    except UnicodeEncodeError:
        human = human.replace("Ω", "ohm").encode(encoding, "replace").decode(encoding)
    emit(ctx, data, human)


def _npz_name(path: str) -> str:
    return path if path.endswith(".npz") else path + ".npz"       # numpy would add it: name the file written


def _same_file(first: str, second: str) -> bool:
    def key(path: str) -> str:
        return os.path.normcase(os.path.realpath(path))

    if key(first) == key(second):
        return True
    try:
        return os.path.samefile(first, second)                  # a link to the same file
    except OSError:
        return False                                            # one of them does not exist yet


def _reserve(path: Path, tag: str, avoid: Iterable[Path] = ()) -> Path:
    """A new, empty file next to `path` that nobody else can be using: a unique name that keeps the suffix
    last (numpy adds .npz to any other name), made by the system, and never one of the paths in `avoid`
    (the command's other outputs, which may not exist yet)."""
    avoid = list(avoid)
    while True:
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.stem}.", suffix=f".{tag}{path.suffix}")
        os.close(descriptor)
        # Resolved now that the candidate exists: Windows maps names such as "x.npz." onto "x.npz" only then.
        taken = {os.path.normcase(os.path.realpath(other)) for other in avoid}
        if os.path.normcase(os.path.realpath(name)) not in taken and not any(
                _same_file(name, str(other)) for other in avoid):
            return Path(name)
        os.unlink(name)                                         # new a moment ago: nothing else is lost


def _not_a_folder(path: Path) -> None:
    if path.is_dir():
        raise IsADirectoryError(errno.EISDIR, "that is a directory, not a file", str(path))


def _could_not_put_back(path: Path, aside: Path | None, error: BaseException) -> None:
    """Say where the earlier file is after putting it back failed. Best effort: nothing here may raise, so the
    caller's first error is still the one raised; if the files cannot be checked the backup is named anyway."""
    try:
        try:
            if aside is None:
                state = "it did not exist before"
            elif not aside.exists():
                return                                          # it went back after all
            elif path.exists():
                state = f"the earlier file is also in {aside}"
            else:
                state = f"the earlier file is {aside}"
        except BaseException:                                   # cannot look, or a further Ctrl-C
            state = f"the earlier file may be {aside}"
        log.warning("could not put %s back (%s): %r", path, state, error)
    except BaseException:
        pass


def _publish(parts: list[tuple[Path, Path]]) -> None:
    """Move each finished temporary file onto its destination. An earlier file is set aside first, and if any
    step fails every destination goes back to what it was, so the command leaves either all of its files or
    none of them. The original error is the one raised, whatever the cleanup does."""
    done: list[tuple[Path, Path | None]] = []                   # destination, its earlier file set aside
    for _, path in parts:
        _not_a_folder(path)                                     # before anything is moved
    try:
        for temporary, path in parts:
            aside = None
            _not_a_folder(path)                                 # and again, right before it is set aside
            if path.exists():
                aside = _reserve(path, "old", [p for _, p in parts] + [t for t, _ in parts])
                try:
                    os.replace(path, aside)
                except BaseException:
                    # Ctrl-C can land after the rename took effect: then `aside` is the only copy. A failure or
                    # a second Ctrl-C while putting it back must not lose track of it; the first error is raised.
                    try:
                        if path.exists():
                            aside.unlink(missing_ok=True)       # the move did not happen
                        else:
                            os.replace(aside, path)             # it did: put it back
                    except BaseException as e:
                        _could_not_put_back(path, aside, e)
                    raise
            done.append((path, aside))
            os.replace(temporary, path)
    except BaseException:
        for path, aside in reversed(done):
            try:
                if aside is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(aside, path)
            except BaseException as e:                          # a failure or a second Ctrl-C: carry on
                _could_not_put_back(path, aside, e)
        raise
    for _, aside in done:
        if aside is not None:
            with contextlib.suppress(OSError):
                aside.unlink()


@contextlib.contextmanager
def _output_files(*destinations: str | None) -> Iterator[Callable[[str], Path]]:
    """Files that appear only if every one of them was written whole, so a failed command creates nothing
    and leaves earlier files alone. `destinations`: every file the command may write (None ignored), so no
    temporary name can be one of them. Yields a function: destination -> the temporary file to write instead."""
    parts: list[tuple[Path, Path]] = []
    outputs = [Path(d) for d in destinations if d]

    def part(destination: str) -> Path:
        path = Path(destination)
        temporary = _reserve(path, "part", outputs + [path])
        parts.append((temporary, path))
        return temporary

    try:
        yield part
        _publish(parts)
    finally:
        for temporary, _ in parts:
            with contextlib.suppress(OSError):  # never hides the error that got us here
                temporary.unlink(missing_ok=True)


def _target(ctx: click.Context) -> tuple[str | None, bool, str]:
    """The port, whether it is the simulated meter, and that meter's mode."""
    port, fake = ctx.obj["fluke_port"], ctx.obj["fluke_fake"]
    mode = os.environ.get(_FAKE_MODE_ENV) or "scope"
    if fake and mode not in _FAKE_MODES:
        raise ValueError(f"{_FAKE_MODE_ENV} must be one of {', '.join(_FAKE_MODES)}, not {mode!r}")
    if not fake and not port:
        raise click.UsageError(f"no meter port: give --port (for example: freescope-cli fluke --port COM6 id) "
                               f"or set {_PORT_ENV}. --fake uses a simulated meter instead.", ctx)
    return port, fake, mode


def _open(ctx: click.Context) -> Fluke123:
    port, fake, mode = _target(ctx)
    return Fluke123.open(port, fake=fake, fake_mode=mode)


@contextlib.contextmanager
def _exit_codes(ctx: click.Context) -> Iterator[None]:
    """Map errors to exit codes without tracebacks."""
    try:
        yield
    except (click.ClickException, click.exceptions.Exit):
        raise
    except (DsoError, ValueError, OSError) as e:
        click.echo(f"error: {e}", err=True)
        ctx.exit(2)
    except KeyboardInterrupt:
        click.echo("interrupted", err=True)
        ctx.exit(130)
    except Exception as e:  # noqa: BLE001 - anything unexpected is an error (2), never a traceback
        click.echo(f"error: {type(e).__name__}: {e}", err=True)
        ctx.exit(2)


def _meter_command(fn=None, *, check: Callable[[dict], None] | None = None):
    """Open the meter, run, close; map errors to exit codes without tracebacks. `check(arguments)` runs first,
    before the meter is opened, and refuses with a ValueError."""
    def decorate(fn):
        @functools.wraps(fn)
        @click.pass_context
        def wrapper(ctx: click.Context, *args, **kwargs):
            with _exit_codes(ctx):
                if check is not None:
                    check(kwargs)
                with _open(ctx) as meter:           # closed before any handler above runs
                    fn(ctx, meter, *args, **kwargs)
        return wrapper

    return decorate if fn is None else decorate(fn)


@click.group()
@click.option("--port", envvar=_PORT_ENV, metavar="PORT",
              help=f"Serial port of the meter's optical cable, for example COM6 (default: ${_PORT_ENV}).")
@click.option("--fake", is_flag=True,
              help=f"Use the built-in simulated meter (no hardware, no port); ${_FAKE_MODE_ENV} is "
                   "scope (default), trend or roll.")
@click.pass_context
def fluke(ctx: click.Context, port, fake):
    """Control a Fluke 123 ScopeMeter over its serial cable: freescope-cli fluke --port COM6 id

    --json goes before `fluke`: freescope-cli --json fluke --port COM6 readings
    """
    ctx.obj["fluke_port"] = port
    ctx.obj["fluke_fake"] = fake or ctx.obj["fake"]


# ---- identity, status and readings ---------------------------------------------------------------------

@fluke.command(name="id")
@_meter_command
def id_(ctx, meter: Fluke123):
    """The meter's identity, firmware and remote interface version (CV)."""
    interface = meter.interface_version()
    _emit(ctx, {"identity": meter.identity, "firmware": meter.firmware, "interface": interface},
          f"{meter.identity}\nfirmware {meter.firmware}\ninterface {interface}")


@fluke.command()
@_meter_command
def status(ctx, meter: Fluke123):
    """The status word and the error word (reading the error word clears it on the meter)."""
    state = meter.status()
    error_word, error = meter.error_word()
    _emit(ctx, {"word": state.word, "flags": state.flags, "error_word": error_word, "error": error},
          f"status {state.word}: {', '.join(state.flags) or 'no flags'}\nerror word {error_word}: {error}")


def _show_readings(ctx, values: dict[str, float | None]) -> None:
    _emit(ctx, values, "\n".join(f"{name:<11} {'--' if value is None else format(value, '.9g')}"
                                 for name, value in values.items()))


@fluke.command()
@click.argument("names", nargs=-1)
@_meter_command
def readings(ctx, meter: Fluke123, names):
    """The meter's displayed readings (-- where it has none).

    NAMES are A or B, a dot, and main, sub, max, avg, min, max_time, avg_time or min_time, for example
    A.main. The default is each input's main and sub reading, plus the statistics while TrendPlot is on.
    """
    _show_readings(ctx, meter.readings(names or None))


# ---- captures ------------------------------------------------------------------------------------------

def write_fluke_csv(capture: Capture, path) -> None:
    """One row per sample. A and B are separate downloads, so each has its own columns: time from the
    trigger, the value and, for a min/max capture, the minimum and maximum. Rows run to the longer input;
    the shorter one's cells are left empty."""
    header: list[str] = []
    columns: list[list[str]] = []
    for channel, trace in sorted(capture.traces.items()):
        letter = _INPUT_NAMES[channel]
        header += [f"{letter} time_s", f"{letter} [{trace.unit}]"]
        columns += [[f"{t:.9g}" for t in trace.time_from_trigger], [f"{v:.6g}" for v in trace.volts]]
        if trace.envelope is not None:
            header += [f"{letter} min [{trace.unit}]", f"{letter} max [{trace.unit}]"]
            columns += [[f"{v:.6g}" for v in side] for side in trace.envelope]
    rows = max((len(column) for column in columns), default=0)
    with open(Path(path), "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows([column[i] if i < len(column) else "" for column in columns] for i in range(rows))


def _check_capture_outputs(arguments: dict) -> None:
    """Two outputs must not be the same file, whatever suffix each gets: the second would replace the first."""
    npz, csv_path = arguments.get("npz_path"), arguments.get("csv_path")
    if npz and csv_path and _same_file(_npz_name(npz), csv_path):
        raise ValueError(f"--npz and --csv name the same file ({_npz_name(npz)}); nothing was sent to the meter")
    for path in (_npz_name(npz) if npz else None, csv_path):
        if path and Path(path).is_dir():
            raise ValueError(f"{path} is a directory, not a file; nothing was sent to the meter")


@fluke.command()
@click.argument("inputs", type=click.Choice(("A", "B", "AB"), case_sensitive=False), default="A",
                metavar="[A|B|AB]")
@click.option("--minmax", is_flag=True, help="Download the min/max record (not while TrendPlot is on).")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save samples as CSV.")
@click.option("--npz", "npz_path", type=click.Path(dir_okay=False), help="Save capture as NumPy .npz.")
@_meter_command(check=_check_capture_outputs)
def capture(ctx, meter: Fluke123, inputs, minmax, csv_path, npz_path):
    """Download the present trace of input A (default), B or both."""
    captured, _settings = meter.capture(inputs, minmax=minmax)
    saved = {}
    with _output_files(npz_path and _npz_name(npz_path), csv_path) as part:
        if npz_path:
            npz_path = _npz_name(npz_path)
            captured.save(part(npz_path))
            saved["npz"] = npz_path
        if csv_path:
            write_fluke_csv(captured, part(csv_path))
            saved["csv"] = csv_path
    data = {"triggered": captured.triggered, "timestamp": captured.timestamp.isoformat(), "channels": {}, **saved}
    lines = [f"captured {' and '.join(inputs)}" + ("" if captured.triggered else "  (NOT triggered)")]
    for channel, trace in sorted(captured.traces.items()):
        low, high = trace.envelope if trace.envelope is not None else (trace.volts, trace.volts)
        summary = {"points": len(trace.volts), "srate": trace.srate, "unit": trace.unit,
                   "min": float(low.min()), "max": float(high.max())}
        letter = _INPUT_NAMES[channel]
        data["channels"][letter] = summary
        lines.append(f"  {letter}: {summary['points']} points @ {format_eng(trace.srate, 'Sa/s')}, "
                     f"min {format_eng(summary['min'], trace.unit)}, max {format_eng(summary['max'], trace.unit)}")
    lines += [f"  saved {path}" for path in saved.values()]
    _emit(ctx, data, "\n".join(lines))


# ---- TrendPlot -----------------------------------------------------------------------------------------

def _write_trend_csv(record: TrendRecord, path) -> None:
    """One row per time step, timed from the first pair; a cell without a value is left empty."""
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time_s", f"min [{record.unit}]", f"max [{record.unit}]"])
        for i, values in enumerate(zip(record.minimum, record.maximum)):
            writer.writerow([f"{i * record.step_s:.9g}", *("" if np.isnan(v) else f"{v:.6g}" for v in values)])


@fluke.group()
def trend():
    """TrendPlot: download a record or read its statistics."""


@trend.command()
@click.argument("channel", type=click.Choice(("A", "B"), case_sensitive=False), metavar="A|B")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False),
              help="Save as CSV: time_s from the first pair, min and max (empty where there is no value).")
@_meter_command
def download(ctx, meter: Fluke123, channel, csv_path):
    """Download the TrendPlot record of input A or B."""
    record = meter.trend(channel)
    pairs = len(record.minimum)
    missing = int((np.isnan(record.minimum) | np.isnan(record.maximum)).sum())
    start, stamp = (None if when is None else when.isoformat()
                    for when in (record.meter_start, record.meter_stamp))
    data = {"channel": record.channel, "unit": record.unit, "step_s": record.step_s, "meter_start": start,
            "meter_stamp": stamp, "pairs": pairs, "nan": missing}
    lines = [f"TrendPlot {record.channel}: {pairs} pairs of {format_eng(record.step_s, 's')}, "
             f"{missing} without a value, in {record.unit}",
             f"  meter clock: first pair {start or 'unknown'}, newest pair {stamp or 'unknown'}"]
    if csv_path:
        with _output_files(csv_path) as part:
            _write_trend_csv(record, part(csv_path))
        data["csv"] = csv_path
        lines.append(f"  saved {csv_path}")
    _emit(ctx, data, "\n".join(lines))


@trend.command()
@_meter_command
def stats(ctx, meter: Fluke123):
    """TrendPlot's maximum, average and minimum of each input, and when they happened (the times are
    seconds since midnight on the meter's clock)."""
    if not meter.trend_active():
        raise ProtocolError("TrendPlot is not on")
    _show_readings(ctx, meter.readings(_TREND_STATISTICS))


# ---- screen --------------------------------------------------------------------------------------------

@fluke.command()
@click.argument("out", type=click.Path(dir_okay=False))
@_meter_command
def screen(ctx, meter: Fluke123, out):
    """Save the meter's screen to OUT as a PNG (takes about 20 s)."""
    path = str(meter.save_screenshot(out))
    _emit(ctx, {"path": path}, f"saved {path}")


# ---- setups --------------------------------------------------------------------------------------------

_register = click.argument("register", type=click.IntRange(1, 10), metavar="N")


@fluke.group()
def setup():
    """The meter's setup: show it, save and load files, use the meter's registers 1 to 10."""


@setup.command()
@click.option("--raw", is_flag=True, help="Also list every node's id and bytes.")
@click.option("--register", type=click.IntRange(1, 10), metavar="N",
              help="Describe the setup stored in register N instead of the present one.")
@_meter_command
def show(ctx, meter: Fluke123, raw, register):
    """Describe the present setup, or one stored in the meter (--register N)."""
    block = meter.setup(register)
    data: dict = {"text": block.text, "nodes": len(block.nodes)}
    lines = [block.text, f"{len(block.nodes)} nodes"]
    if raw:
        data["raw"] = [{"id": node.id, "hex": node.data.hex()} for node in block.nodes]
        lines += [f"  {node['id']:>3}  {node['hex']}" for node in data["raw"]]
    _emit(ctx, data, "\n".join(lines))


@setup.command()
@click.argument("file", type=click.Path(dir_okay=False))
@_meter_command
def save(ctx, meter: Fluke123, file):
    """Save the present setup to FILE (.fluke-setup.json is added to a name without it)."""
    path = str(meter.save_setup(file))
    _emit(ctx, {"path": path}, f"saved {path}")


@setup.command()
@click.argument("file", type=click.Path())
@_meter_command
def load(ctx, meter: Fluke123, file):
    """Give the meter the setup in FILE: only an unchanged file from this model and firmware."""
    meter.load_setup(file)
    _emit(ctx, {"loaded": file}, f"loaded {file} into the meter")


@setup.command()
@_register
@_meter_command
def store(ctx, meter: Fluke123, register):
    """Store the present setup in the meter's register N (1 to 10)."""
    meter.store_setup(register)
    _emit(ctx, {"command": "setup store", "register": register}, f"setup stored in register {register}")


@setup.command()
@_register
@_meter_command
def recall(ctx, meter: Fluke123, register):
    """Recall the setup in the meter's register N (1 to 10)."""
    meter.recall_setup(register)
    _emit(ctx, {"command": "setup recall", "register": register}, f"setup recalled from register {register}")


# ---- actions -------------------------------------------------------------------------------------------

def _action(name: str, method: str, done: str, help_text: str) -> None:
    """A command that is one meter action without arguments."""
    @_meter_command
    def run(ctx, meter: Fluke123):
        getattr(meter, method)()
        _emit(ctx, {"command": name}, done)

    fluke.command(name=name, help=help_text)(run)


_action("auto", "auto_set", "auto set done", "Auto set, as the AUTO key does.")
_action("default", "default_setup", "default setup restored", "Restore the default setup.")
_action("arm", "arm", "trigger armed for a single shot", "Arm the trigger for a single shot.")
_action("trigger", "force_trigger", "trigger forced", "Force a trigger.")
_action("reset", "reset", "meter reset", "Reset the meter.")


@fluke.command()
@click.argument("state", type=click.Choice(("lock", "unlock"), case_sensitive=False), metavar="lock|unlock")
@_meter_command
def keypad(ctx, meter: Fluke123, state):
    """Lock the meter's keypad (F4 stays live) or unlock it."""
    locked = state == "lock"
    meter.keypad(locked)
    _emit(ctx, {"command": "keypad", "locked": locked},
          "keypad locked (F4 stays live)" if locked else "keypad unlocked")


@fluke.command()
@click.argument("state", type=click.Choice(("on", "off"), case_sensitive=False), metavar="on|off")
@click.pass_context
def power(ctx, state):
    """Switch the meter off, or on again (it only switches on while on its power adapter).

    A meter that is off hears nothing but the switch-on command, at 1200 baud, so `on` does not look for
    the meter first. Following the manual; not yet verified on a real meter.
    """
    on = state.lower() == "on"
    with _exit_codes(ctx):
        if on:
            port, fake, mode = _target(ctx)
            Fluke123.switch_on(port, fake=fake, fake_mode=mode)
        else:
            with _open(ctx) as meter:
                meter.power_off()               # the meter is then off and at 1200 baud: closing sends nothing
        _emit(ctx, {"command": "power", "on": on}, "meter switched on" if on else "meter switched off")


def _require_yes(ctx: click.Context, param: click.Parameter, yes: bool) -> bool:
    """Checked while the arguments are parsed, so a refusal happens before the meter is even opened."""
    if not yes and not ctx.resilient_parsing:
        raise click.UsageError(_CLEAR_MEMORY_WARNING, ctx)
    return yes


@fluke.command(name="clear-memory")
@click.option("--yes", is_flag=True, callback=_require_yes, help="Really erase the meter's memories.")
@_meter_command
def clear_memory(ctx, meter: Fluke123, yes):
    """Erase all of the meter's memories. Needs --yes."""
    meter.clear_memory()
    _emit(ctx, {"command": "clear-memory"}, "all the meter's memories cleared")


# ---- clock ---------------------------------------------------------------------------------------------

@fluke.command()
@click.option("--sync", is_flag=True, help="Set the meter's clock to this computer's local time.")
@_meter_command
def clock(ctx, meter: Fluke123, sync):
    """Read the meter's clock, or set it from this computer."""
    if not sync:
        now = meter.clock().isoformat()
        _emit(ctx, {"clock": now}, f"meter clock {now}")
        return
    previous = meter.sync_clock().isoformat()
    now = meter.clock().isoformat()
    _emit(ctx, {"clock": now, "previous": previous}, f"meter clock set to {now} (it was {previous})")
