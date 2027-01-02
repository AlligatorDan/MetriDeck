"""`metrideck` command-line interface and desktop app launcher.

Run without a command (`metrideck` or `metrideck --demo`) to launch the desktop GUI (lazily importing
PySide6). With a command (`metrideck info`, `capture`, `check`, `log`, `service`, ...), runs headless
with zero Qt imports.

Commands act on the Hantek scope unless `-i NAME` names a configured Fluke 123, for which `capture`, `measure`
and `watch` have versions of their own (cli_fluke.py). `log` is the exception: it takes its instruments from
its own readings and opens each of them once, so several instruments go into one log.

Exit codes: 0 ok/pass, 1 check failed (including no signal), 2 error (scope/USB/arguments).
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path

import click

from . import hardware as hw
from .analysis import WINDOWS, UNITS, UnusableSignal
from .cli_fluke import FLUKE_VARIANTS, CliError, _exit_codes, _fake_mode, fluke, fluke_channel
from .auxio.driver import open_io_driver
from .cli_io import bench_safe, io
from .cli_lcr import lcr
from .cli_mask import mask
from .cli_report import report
from .cli_run import run
from .cli_scpi import SCPI_SCOPE_VARIANTS, drivers, import_cmd, load, meter, psu
from .datalog import (CsvLogWriter, FlukeSource, HantekSource, IoSource, LogDefinition, LogRunner, OpenLcrSource,
                      ReadingRef, ScpiProfileSource, ScpiScopeSource, TriggerRule, Waveform, export_log_parquet,
                      header_units, parquet_available)
from .drivers.loader import REGISTRY as DRIVER_REGISTRY
from .datalog.definition import validate as validate_log_definition
from .datalog.runner import pc_now, with_the_names_known
from .errors import CheckFailed, DsoError, NoTrigger
from .instruments.fluke import Fluke123
from .instruments.fluke.profiles import PROFILES
from .instruments.openlcr import OpenLCR
from .instruments import registry
from .instruments.models import MODELS, all_models, get_model
from .instruments.registry import HANTEK, InstrumentConfig, add_instrument, load_instruments, remove_instrument
from .instruments.scpi_scopes import ScpiScopeBase
from .scope import COMPUTED_ITEMS, Scope
from .service import launch
from .service.client import RemoteTransport
from .units import format_eng, parse_eng, parse_range
from .waveform import Capture

_UNITS = {"scale": "V/div", "offset": "V", "level": "V", "freq": "Hz", "amplitude": "V", "position": "s",
          "srate": "Sa/s", "duty": "%", "width": "s", "time": "s", "holdoff": "s", "high": "V", "low": "V",
          "scl_level": "V", "sda_level": "V", "clk_level": "V", "data_level": "V", "deviation": "Hz", "depth": "%"}
_ACTION_ORDER = ("capture", "measure", "watch", "fluke", "lcr", "log", "io")     # how "(available: ...)" lists them
_NOT_RUNNING = "MetriDeck service not running"
_OLD_SERVICE_NOTICE = "The running service is older: restart it to see other instruments."
_SAVED_NOTICE = "Saved; the running service will use it after a restart."


def _channel(value: str) -> int:
    v = value.lower().removeprefix("ch")
    if v not in ("1", "2"):
        raise click.BadParameter(f"channel must be ch1 or ch2, got {value!r}")
    return int(v)


def _channel_arg(ctx: click.Context, param: click.Parameter, value: str) -> int | str:
    """A CHANNEL argument as the instrument `-i` named takes it: 1..N for oscilloscopes, a Fluke input
    letter (or its number) for a Fluke."""
    instrument = (ctx.obj or {}).get("instrument", HANTEK)
    if instrument.model == HANTEK.model:
        return _channel(value)
    desc = get_model(instrument.model)
    if desc is not None and "waveform_source" in desc.capabilities:
        s = value.strip().lower().removeprefix("ch")
        if s.isdigit() and 1 <= int(s) <= max(1, len(desc.channels)):
            return int(s)
        raise click.BadParameter(f"expected ch1..ch{len(desc.channels)}, got {value!r}")
    return fluke_channel(ctx, value)


def _instrument(ctx: click.Context, name: str | None) -> InstrumentConfig:
    if name is None or name == HANTEK.id:
        return HANTEK                       # the registry is not read for the scope
    configs = load_instruments()
    config = registry.find_instrument(name, configs=configs)
    if config is None:
        if (ctx.obj or {}).get("fake"):
            reg = DRIVER_REGISTRY.get(name)
            if reg is not None and "waveform_source" in reg.model.capabilities:
                return InstrumentConfig(name, name, port=None, address=None)
        raise click.UsageError(f"no instrument named {name!r} (configured: {', '.join(c.id for c in configs)})",
                               ctx)
    return config


def _run_variant(ctx: click.Context, instrument: InstrumentConfig, args: tuple, kwargs: dict):
    """The command as an instrument other than the Hantek does it, if it can."""
    model = get_model(instrument.model)
    name = ctx.command.name
    if model is None:
        raise DsoError(f"unknown instrument model {instrument.model!r}")
    if "waveform_source" in model.capabilities and name in SCPI_SCOPE_VARIANTS:
        return SCPI_SCOPE_VARIANTS[name](ctx, instrument, *args, **kwargs)
    if name not in model.actions or name not in FLUKE_VARIANTS:
        available = ", ".join(action for action in _ACTION_ORDER if action in model.actions)
        raise DsoError(f"{name} is not available on {model.display_name} (available: {available})")
    return FLUKE_VARIANTS[name](ctx, instrument, *args, **kwargs)


def _units_for(target: str) -> dict:
    if target == "timebase":
        return {**_UNITS, "scale": "s/div"}
    return _UNITS


def _emit(ctx: click.Context, data: dict, human: str) -> None:
    if ctx.obj["json"]:
        click.echo(json.dumps(data, default=str))
    else:
        click.echo(human)


def _show(d: dict, units: dict | None = None) -> str:
    units = units or _UNITS
    parts = []
    for k, v in d.items():
        if isinstance(v, dict):
            parts.append(f"{k}({_show(v, units).replace('  ', ' ')})")
        elif isinstance(v, bool):
            parts.append(f"{k}={'on' if v else 'off'}")
        elif isinstance(v, float):
            parts.append(f"{k}={format_eng(v, units.get(k, '')).replace(' ', '')}")
        else:
            parts.append(f"{k}={v}")
    return "  ".join(parts)


def _waiting_notice(what: str):
    """An `on_wait` that says once, on stderr, that another program has the instrument."""
    noticed: list[bool] = []

    def on_wait(holder):
        if noticed:
            return
        noticed.append(True)
        click.echo(f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with the "
                   f"{what}…" if holder else f"waiting for the {what}…", err=True)
    return on_wait


def _open(ctx: click.Context) -> Scope:
    o = ctx.obj
    return Scope.open(o["resource"], fake=o["fake"], strict=o["strict"], timeout_ms=int(o["timeout"] * 1000),
                      direct=o["direct"], kind="client", name=f"metrideck {ctx.info_name}",
                      wait_s=o["wait_scope"], on_wait=_waiting_notice("scope"))


def _refuse_big_csv(fn):
    """Validate capture output flags (--csv limit, --out/--npz conflict, --format pre-flight, same-file collision)
    before opening any hardware."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from .storage import CAPTURE_SUFFIXES, format_extension, resolve_storage_format

        pts = kwargs.get("points")
        csv_path = kwargs.get("csv_path")
        npz_path = kwargs.get("npz_path")
        out_path = kwargs.get("out_path")
        storage_format = kwargs.get("storage_format", "auto")

        if out_path and npz_path:
            raise click.UsageError("pass either --out or --npz, not both")
        if csv_path and pts and pts > Capture.CSV_MAX_ROWS:
            raise click.BadParameter(f"{pts} rows is too many for a CSV (limit {Capture.CSV_MAX_ROWS}); "
                                     "save the capture with --out / --npz instead", param_hint="--csv")
        data_target = out_path or npz_path
        if data_target:
            use_fmt = "npz" if (npz_path and not out_path and storage_format == "auto") else storage_format
            try:
                actual_fmt, _ = resolve_storage_format(use_fmt, pts or 0, path_hint=data_target)
            except (ImportError, ValueError) as exc:
                raise CliError(str(exc)) from exc
            if csv_path:
                target = Path(data_target)
                want_ext = format_extension(actual_fmt)
                if target.suffix.lower() != want_ext:
                    if target.suffix.lower() in CAPTURE_SUFFIXES or not target.suffix:
                        target = target.with_suffix(want_ext)
                    else:
                        target = target.with_name(target.name + want_ext)
                if os.path.normcase(os.path.abspath(str(target))) == os.path.normcase(os.path.abspath(str(csv_path))):
                    raise click.UsageError(f"--out/--npz and --csv name the same file ({target})")
        return fn(*args, **kwargs)
    return wrapper


def command(fn=None, *, lazy: bool = False):
    """Open the scope, run, close; map errors to exit codes without tracebacks. With `-i` naming another
    instrument, that instrument's version of the command runs instead (it opens the instrument itself).

    lazy=True passes a function that opens the scope on first call instead (for commands that can work on a
    saved capture without touching the scope).
    """
    if fn is None:
        return functools.partial(command, lazy=lazy)

    @functools.wraps(fn)
    @click.pass_context
    def wrapper(ctx: click.Context, *args, **kwargs):
        try:
            instrument = ctx.obj["instrument"]
            if instrument.model != HANTEK.model:            # decided before anything is opened
                return _run_variant(ctx, instrument, args, kwargs)
            if lazy:
                with contextlib.ExitStack() as stack:
                    holder: list[Scope] = []

                    def get_scope() -> Scope:
                        if not holder:
                            holder.append(stack.enter_context(_open(ctx)))
                        return holder[0]

                    return fn(ctx, get_scope, *args, **kwargs)
            with _open(ctx) as scope:
                return fn(ctx, scope, *args, **kwargs)
        except CheckFailed as e:
            _emit(ctx, {"channel": e.channel, "item": e.item, "value": e.value, "low": e.low, "high": e.high,
                        "passed": False, "reason": e.reason}, f"FAIL  {e}")
            ctx.exit(1)
        except (DsoError, ValueError, KeyError, OSError) as e:
            msg = e.args[0] if isinstance(e, KeyError) and e.args else e
            click.echo(f"error: {msg}", err=True)
            ctx.exit(2)
        except KeyboardInterrupt:
            if fn.__name__ == "watch":
                ctx.exit(0)                      # Ctrl-C is how watch is meant to end
            click.echo("interrupted", err=True)
            ctx.exit(130)                        # never 0: an aborted check is not a pass
        except (click.ClickException, click.exceptions.Exit):
            raise
        except Exception as e:  # noqa: BLE001 - anything unexpected is an error (2), not a check failure (1)
            click.echo(f"error: {type(e).__name__}: {e}", err=True)
            ctx.exit(2)
    return wrapper


_CLI_ONLY_OPTIONS = (
    ("instrument_name", "-i/--instrument"),
    ("fake", "--fake"),
    ("resource", "--resource"),
    ("timeout", "--timeout"),
    ("strict", "--strict"),
    ("as_json", "--json"),
    ("direct", "--direct"),
    ("wait_scope", "--wait-scope"),
)


def _launch_gui(ctx: click.Context, *, demo: bool) -> None:
    """Lazily import GUI dependencies and launch MetriDeck (exits 2 with install hint if PySide6 is absent)."""
    import importlib.util

    if importlib.util.find_spec("PySide6") is None or importlib.util.find_spec("pyqtgraph") is None:
        click.echo('error: the desktop app requires GUI dependencies. Install with: pip install "metrideck[gui]"',
                   err=True)
        ctx.exit(2)
    from .desk import launch as desk_launch

    argv = ["metrideck", "--demo"] if demo else ["metrideck"]
    rc = desk_launch.main(argv)
    ctx.exit(rc)


@click.group(invoke_without_command=True)
@click.option("--demo", is_flag=True,
              help="Launch the desktop app in isolated demo mode (no hardware).")
@click.option("-i", "--instrument", "instrument_name", metavar="NAME",
              help="The instrument to use: hantek (the default) or a configured one (metrideck instruments "
                   "list). On a Fluke 123: capture, measure, watch and fluke.")
@click.option("--fake", is_flag=True, help="Use the built-in simulated instrument (no hardware).")
@click.option("--resource", default=None, help="VISA resource string (default: first DSO2000 found).")
@click.option("--timeout", default=3.0, show_default=True, help="I/O timeout in seconds.")
@click.option("--strict", is_flag=True, help="Error if the scope keeps a different value than requested.")
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of text.")
@click.option("--direct", is_flag=True,
              help="Open the instrument directly (USB or serial port), not through the scope service. "
                   "Refused for log, which always uses the service.")
@click.option("--wait-scope", "wait_scope", type=float, default=None, metavar="S",
              help="Seconds to wait for another program to finish with the instrument (default: wait "
                   "indefinitely).")
@click.pass_context
def main(ctx: click.Context, demo, instrument_name, fake, resource, timeout, strict, as_json, direct, wait_scope):
    """MetriDeck bench automation CLI and desktop app (launch GUI when run with no command)."""
    logging.basicConfig(level=logging.WARNING, format="warning: %(message)s", stream=sys.stderr)
    ctx.obj = {"fake": fake, "resource": resource, "timeout": timeout, "strict": strict, "json": as_json,
               "direct": direct, "wait_scope": wait_scope, "instrument_name": instrument_name}
    if ctx.invoked_subcommand is None:
        for param_name, flag in _CLI_ONLY_OPTIONS:
            if ctx.get_parameter_source(param_name) == click.core.ParameterSource.COMMANDLINE:
                if param_name == "fake":
                    raise click.UsageError(
                        "--fake requires a command (e.g. 'metrideck --fake info'); use 'metrideck --demo' "
                        "to launch the simulated desktop app", ctx)
                raise click.UsageError(
                    f"{flag} requires a command (run 'metrideck --help' to list commands)", ctx)
        _launch_gui(ctx, demo=demo)
        return
    if demo:
        raise click.UsageError(
            "--demo launches the desktop app without a command; use --fake for simulated CLI commands", ctx)
    # `log` names the instruments it opens inside its own readings, `service` manages the daemon itself, and `safe` is
    # for all of them, so resolve `-i` only for the commands that act on a single instrument
    ctx.obj["instrument"] = (HANTEK if ctx.invoked_subcommand in ("log", "mask", "safe", "service")
                             else _instrument(ctx, instrument_name))


@main.command()
@command
def info(ctx, scope: Scope):
    """Identity and a summary of the current settings."""
    ident = scope.identity
    data = {"identity": ident.__dict__, "running": scope.running, "ch1": scope.ch1.get(), "ch2": scope.ch2.get(),
            "timebase": scope.timebase.get(), "trigger": scope.trigger.get(), "gen": scope.gen.get()}
    lines = [f"{ident.model}  serial {ident.serial}  firmware {ident.firmware}  "
             f"({'running' if data['running'] else 'stopped'})"]
    for k in ("ch1", "ch2", "timebase", "trigger", "gen"):
        lines.append(f"{k:9s} {_show(data[k], _units_for(k))}")
    _emit(ctx, data, "\n".join(lines))


_TARGETS = ("ch1", "ch2", "timebase", "trigger", "gen", "acquire")


def _group(scope: Scope, target: str):
    return {"ch1": scope.ch1, "ch2": scope.ch2, "timebase": scope.timebase, "trigger": scope.trigger,
            "gen": scope.gen, "acquire": scope.acquire}[target]


@main.command()
@click.argument("target", type=click.Choice(_TARGETS, case_sensitive=False))
@command
def get(ctx, scope: Scope, target):
    """Show settings of ch1, ch2, timebase, trigger or gen."""
    data = _group(scope, target.lower()).get()
    _emit(ctx, data, f"{target}: {_show(data, _units_for(target.lower()))}")


def _parse_bool(v: str) -> bool:
    lv = v.lower()
    if lv in ("1", "on", "true", "yes"):
        return True
    if lv in ("0", "off", "false", "no"):
        return False
    raise ValueError(f"expected on/off, got {v!r}")


_SET_KEYS = {
    "ch": {"enabled": _parse_bool, "scale": parse_eng, "offset": parse_eng, "coupling": str, "probe": parse_eng,
           "bwlimit": _parse_bool, "invert": _parse_bool},
    "timebase": {"scale": parse_eng, "position": parse_eng},
    "trigger": {"source": lambda v: _channel(v), "level": parse_eng, "slope": str, "sweep": str,
                "holdoff": parse_eng},
}


@main.command(name="set")
@click.argument("target", type=click.Choice(("ch1", "ch2", "timebase", "trigger"), case_sensitive=False))
@click.argument("pairs", nargs=-1, required=True)
@command
def set_(ctx, scope: Scope, target, pairs):
    """Change settings: metrideck set ch1 scale=2 offset=0 | metrideck set timebase scale=500u | metrideck set trigger source=ch1 level=2.5"""
    target = target.lower()
    table = _SET_KEYS["ch" if target.startswith("ch") else target]
    kw = {}
    for p in pairs:
        if "=" not in p:
            raise ValueError(f"expected KEY=VALUE, got {p!r}")
        k, v = p.split("=", 1)
        k = k.strip().lower()
        if k not in table:
            raise ValueError(f"unknown {target} setting {k!r}; choose from {', '.join(table)}")
        kw[k] = table[k](v.strip())
    if target == "trigger":
        sweep = kw.pop("sweep", None)
        holdoff = kw.pop("holdoff", None)
        out = scope.trigger.edge(**kw) if kw else {}
        if sweep is not None:
            scope.trigger.sweep = sweep
            out["sweep"] = scope.trigger.sweep
        if holdoff is not None:
            scope.trigger.holdoff = holdoff
            out["holdoff"] = scope.trigger.holdoff
    else:
        out = _group(scope, target).set(**kw)
    _emit(ctx, out, f"{target}: {_show(out, _units_for(target))}")


@main.command()
@click.argument("shape", type=click.Choice(list(hw.DDS_SHAPES) + ["off", "on"], case_sensitive=False))
@click.argument("freq", required=False)
@click.argument("amp", required=False)
@click.option("--offset", default="0", show_default=True, help="DC offset in volts.")
@click.option("--duty", default=None, help="Duty cycle in % (square wave).")
@click.option("--on/--off", "on", default=True, show_default=True, help="Switch the output on or off.")
@command
def gen(ctx, scope: Scope, shape, freq, amp, offset, duty, on):
    """Built-in generator: metrideck gen sine 1k 2 | metrideck gen square 5k 3.3 --duty 25 | metrideck gen off"""
    shape = shape.lower()
    if shape in ("off", "on"):
        if ctx.get_parameter_source("on") is click.core.ParameterSource.COMMANDLINE and on != (shape == "on"):
            raise ValueError(f"gen {shape} and --{'on' if on else 'off'} contradict each other")
        scope.gen.enabled = shape == "on"
        out = {"enabled": scope.gen.enabled}
    else:
        if freq is None or amp is None:
            raise ValueError("usage: metrideck gen SHAPE FREQ AMP (e.g. metrideck gen sine 1k 2)")
        if not on:
            scope.gen.enabled = False           # first: the new settings are not for a live output
        out = scope.gen.set(shape, parse_eng(freq), parse_eng(amp), parse_eng(offset),
                            None if duty is None else parse_eng(duty))
        scope.gen.enabled = on
        out["enabled"] = scope.gen.enabled
    _emit(ctx, out, f"gen: {_show(out)}")



def _load_samples(path: str):
    """A .npy array, or text with numbers separated by commas, spaces or newlines."""
    import numpy as np

    if path.lower().endswith(".npy"):
        return np.load(path, allow_pickle=False).ravel()
    text = Path(path).read_bytes().decode("utf-8-sig")
    try:
        return np.array([float(v) for v in text.replace(",", " ").split()])
    except ValueError as e:
        raise ValueError(f"{path}: not a list of numbers ({e})") from None


@main.command()
@click.argument("slot", type=click.IntRange(1, 4))
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@command
def arb(ctx, scope: Scope, slot, file):
    """Upload one period from FILE (.csv/.txt/.npy, values -1..1) into ARB slot 1-4 and select it.

    Any number of samples (2 or more) is resampled to the 4096 points the scope needs. Then set
    frequency and amplitude with: metrideck gen arbN FREQ AMP
    """
    samples = _load_samples(file)
    scope.gen.upload_arb(slot, samples)
    out = {"slot": slot, "samples": len(samples), "points": 4096, "shape": scope.gen.shape}
    _emit(ctx, out, f"uploaded {len(samples)} samples to ARB{slot} (resampled to 4096 points); generator shape is now arb{slot}")


def _parse_int(v: str) -> int:
    """Whole number: decimal, engineering (115k) or hex (0x55)."""
    t = v.strip()
    if t.lower().startswith("0x"):
        return int(t, 16)
    x = parse_eng(t[:-1] + "k" if t.endswith("K") else t)       # (1M is a million, and 1m a thousandth)
    if x != int(x):
        raise ValueError(f"expected a whole number, got {v!r}")
    return int(x)


def _parse_int_list(v: str) -> list[int]:
    return [_parse_int(x) for x in v.split(",") if x.strip()]


def _pairs(pairs, table: dict, what: str) -> dict:
    kw = {}
    for p in pairs:
        if "=" not in p:
            raise ValueError(f"expected KEY=VALUE, got {p!r}")
        k, v = p.split("=", 1)
        k = k.strip().lower()
        if k not in table:
            raise ValueError(f"unknown {what} setting {k!r}; choose from {', '.join(table)}")
        kw[k] = table[k](v.strip())
    return kw


def _trigger_keys(mode: str) -> dict:
    """KEY -> parser for one trigger mode, derived from the settings table."""
    from .features import FEATURES
    from .triggers import MODE_ROWS, _INDEXED_BUS

    if mode == "edge":
        return {"source": _channel, "level": parse_eng, "slope": str}
    if mode == "pattern":
        return {"ch1": str, "ch2": str}
    table = {}
    for name, header in MODE_ROWS[mode]:
        if header in _INDEXED_BUS:
            table[name] = _parse_int_list
            continue
        row = FEATURES[header]
        if row.kind == "enum":
            table[name] = _channel if "SOURce" in header else str
        else:
            table[name] = _parse_int if row.kind == "int" else parse_eng
    return table


_TRIGGER_MODES = ("edge", "pulse", "slope", "timeout", "interval", "runt", "video", "pattern", "uart", "lin",
                  "can", "i2c", "spi", "force")


@main.command()
@click.argument("mode", type=click.Choice(_TRIGGER_MODES, case_sensitive=False))
@click.argument("pairs", nargs=-1)
@command
def trigger(ctx, scope: Scope, mode, pairs):
    """Trigger mode and its settings: metrideck trigger pulse when=greater width=400u level=2.5

    Modes: edge pulse slope timeout interval runt video pattern uart lin can i2c spi; `metrideck trigger force`
    forces one acquisition. Bus data takes a comma list: data=0x12,0x34.
    """
    mode = mode.lower()
    if mode == "force":
        if pairs:
            raise ValueError("metrideck trigger force takes no settings")
        scope.trigger.force()
        _emit(ctx, {"forced": True, "running": scope.running}, "trigger forced")
        return
    kw = _pairs(pairs, _trigger_keys(mode), f"{mode} trigger")
    method = getattr(scope.trigger, "slope_time" if mode == "slope" else mode)
    out = method(**kw)
    _emit(ctx, out, f"trigger: {_show(out)}")


@main.command()
@click.argument("pairs", nargs=-1, required=True)
@command
def acquire(ctx, scope: Scope, pairs):
    """Acquisition: metrideck acquire type=average count=16 (type normal|average|peak, count 4..256)"""
    kw = _pairs(pairs, {"type": str, "count": _parse_int}, "acquire")
    out = scope.acquire.set(**kw)
    _emit(ctx, out, f"acquire: {_show(out)}")


@main.command()
@click.argument("kind", type=click.Choice(("am", "fm", "off"), case_sensitive=False))
@click.argument("pairs", nargs=-1)
@command
def mod(ctx, scope: Scope, kind, pairs):
    """Generator modulation: metrideck mod am freq=200 depth=100 | metrideck mod fm freq=1k deviation=500 | metrideck mod off"""
    kind = kind.lower()
    if kind == "off":
        scope.gen.modulate_off()
        _emit(ctx, {"on": False}, "modulation off")
        return
    kw = _pairs(pairs, {"freq": parse_eng, "depth": parse_eng, "deviation": parse_eng, "wave": str}, "mod")
    if "freq" not in kw:
        raise ValueError("usage: metrideck mod am|fm freq=HZ [depth=%|deviation=HZ] [wave=sine|square|ramp]")
    freq = kw.pop("freq")
    out = scope.gen.modulate(kind, freq, **kw)
    _emit(ctx, out, f"modulation: {_show(out)}")


@main.command()
@click.argument("what")
@command
def burst(ctx, scope: Scope, what):
    """Generator burst: metrideck burst 3 (cycles) | metrideck burst infinite | metrideck burst fire | metrideck burst off"""
    w = what.lower()
    if w == "fire":
        scope.gen.fire_burst()
        _emit(ctx, {"fired": True}, "burst fired")
        return
    if w == "off":
        scope.gen.burst_off()
        _emit(ctx, {"on": False}, "burst off")
        return
    out = scope.gen.burst(None if w == "infinite" else _parse_int(w))
    _emit(ctx, out, f"burst: {_show(out)}")

def _item_unit(item: str) -> str:
    return hw.MEASURE_UNITS.get(item, "V")


def _fmt_value(item: str, v) -> str:
    return "--" if v is None else format_eng(v, _item_unit(item))


class _Enabled:
    """Context: optionally switch a channel on for one command, restoring afterwards."""

    def __init__(self, scope: Scope, ch: int, enable: bool):
        self.scope, self.ch, self.enable = scope, ch, enable

    def __enter__(self):
        if self.enable:
            self._ctx = self.scope.preserved()
            self._ctx.__enter__()
            self.scope.channel(self.ch).enabled = True

    def __exit__(self, *exc):
        if self.enable:
            return self._ctx.__exit__(*exc)


_ITEM_HELP = (f"Scope items: {', '.join(hw.MEASURE_ITEMS)}. "
              f"With --computed: {', '.join(COMPUTED_ITEMS)}. "
              "On a Fluke 123 (-i), inputs A and B: main, sub, max, avg, min, max_time, avg_time, min_time.")


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.argument("items", nargs=-1, required=True)
@click.option("--computed", is_flag=True, help="Compute from a captured waveform instead of the scope's own measurement.")
@click.option("--enable", is_flag=True, help="Turn the channel on for this command only.")
@command
def measure(ctx, scope: Scope, channel, items, computed, enable):
    """Measure items on a channel (metrideck measure ch1 freq vpp duty)."""
    with _Enabled(scope, channel, enable):
        m = scope.measure(channel, *items, computed=computed, invalid="none")
    _emit(ctx, m, "\n".join(f"CH{channel} {k} = {_fmt_value(k, v)}" for k, v in m.items()))


measure.help = (measure.help or "") + "\n\n" + _ITEM_HELP


@main.command()
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save samples as CSV.")
@click.option("--npz", "npz_path", type=click.Path(dir_okay=False), help="Save capture as NumPy .npz (or --format).")
@click.option("--out", "out_path", type=click.Path(dir_okay=False), help="Save capture using --format (auto/npz/parquet/hdf5).")
@click.option(
    "--format",
    "storage_format",
    type=click.Choice(["auto", "npz", "parquet", "hdf5"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Storage format for --out / --npz (auto uses .npz <= 1M pts, parquet/hdf5 above).",
)
@click.option("--plot", "plot_path", type=click.Path(dir_okay=False), help="Save a PNG plot (needs matplotlib).")
@click.option("--wait", default=5.0, show_default=True, help="Seconds to wait for a trigger.")
@click.option("--points", default=None, callback=lambda c, p, v: _points(v),
              help="Samples per channel: 4k (default), 40k, 400k, 4M, 8M (one channel). Deep reads are slow.")
@_refuse_big_csv
@command
def capture(ctx, scope: Scope, csv_path, npz_path, out_path, storage_format, plot_path, wait, points):
    """Capture all enabled channels, or read the frozen frame if stopped."""
    from .storage import resolve_storage_format, save_capture_data

    data_target = out_path or npz_path
    use_fmt = "npz" if (npz_path and not out_path and storage_format == "auto") else storage_format
    # Pre-flight format validation BEFORE running a slow deep capture (M2)
    if data_target:
        try:
            resolve_storage_format(use_fmt, points or 0, path_hint=data_target)
        except (ImportError, ValueError) as exc:
            raise CliError(str(exc)) from exc

    cap = _live_capture(ctx, scope, points, wait)
    saved_data_path: str | None = None
    saved_fmt: str | None = None
    fmt_notice: str | None = None
    if data_target:
        try:
            saved_p, saved_fmt, fmt_notice = save_capture_data(cap, data_target, fmt=use_fmt)
        except (ImportError, ValueError) as exc:
            raise CliError(str(exc)) from exc
        saved_data_path = str(saved_p)
    if plot_path:
        cap.plot(plot_path)
    if csv_path:
        cap.to_csv(csv_path)
    data = {"triggered": cap.triggered, "fresh": cap.fresh, "timestamp": cap.timestamp.isoformat(), "channels": {}}
    lines = [f"captured {', '.join(f'CH{c}' for c in sorted(cap.traces))}"
             + ("" if cap.triggered else "  (NOT triggered)")]
    if cap.fresh is not True:
        lines.append(f"  {cap.freshness_label}")
    if cap.fresh is False:
        lines.append("  Voltage conversion uses the scope's current channel offsets.")
    for ch, tr in sorted(cap.traces.items()):
        info = {"points": len(tr.volts), "srate": tr.srate, "freq": tr.freq(), "vpp": tr.vpp(),
                "vmin": tr.vmin(), "vmax": tr.vmax()}
        data["channels"][f"ch{ch}"] = info
        lines.append(f"  CH{ch}: freq {_fmt_value('freq', info['freq'])}, vpp {format_eng(info['vpp'], 'V')}, "
                     f"{info['points']} pts @ {format_eng(tr.srate, 'Sa/s')}")
    if saved_data_path:
        data["npz" if (npz_path and saved_fmt == "npz") else "saved"] = saved_data_path
        data["storage_format"] = saved_fmt
        lines.append(f"  saved {saved_data_path}")
    if fmt_notice:
        data["notice"] = fmt_notice
        lines.append(f"  note: {fmt_notice}")
    for label, p in (("csv", csv_path), ("plot", plot_path)):
        if p:
            data[label] = p
            lines.append(f"  saved {p}")
    _emit(ctx, data, "\n".join(lines))


def _points(v) -> int | None:
    if v is None:
        return None
    try:
        n = parse_eng(str(v))
    except ValueError as e:
        raise click.BadParameter(str(e)) from e
    if n not in hw.DEPTHS:
        raise click.BadParameter(f"{v!r}: choose 4k, 40k, 400k, 4M or 8M")
    return int(n)


class _Progress:
    """Percentage on stderr for deep reads (none with --json)."""

    def __init__(self, ctx):
        self.on = not ctx.obj["json"]
        self.last = -1

    def __call__(self, done: int, total: int) -> None:
        pct = 100 * done // total
        if self.on and pct != self.last:
            self.last = pct
            click.echo(f"\r  reading {done // 1000} of {total // 1000} kB ({pct}%)", err=True,
                       nl=pct == 100)


def _live_capture(ctx, scope: Scope, points, wait):
    deep = points is not None and points > hw.POINTS_PER_CHANNEL
    return scope.capture(timeout_s=wait, points=points, progress=_Progress(ctx) if deep else None)


_FINDER_KEYS: dict[str, dict] = {
    "pulses": {"width_lt": parse_eng, "width_gt": parse_eng, "level": parse_eng, "polarity": str},
    "gaps": {"longer_than": parse_eng, "level": parse_eng},
    "runts": {"low": parse_eng, "high": parse_eng, "polarity": str},
    "outside": {"lo": parse_eng, "hi": parse_eng},
    "period_outliers": {"tol": parse_eng, "expected": parse_eng, "level": parse_eng},
}


def _source_options(fn):
    """--points / --from / --wait for the analysis commands."""
    fn = click.option("--wait", default=5.0, show_default=True, help="Seconds to wait for a trigger.")(fn)
    fn = click.option("--from", "from_path", type=click.Path(dir_okay=False),
                      help="Analyse a saved capture (.npz, .parquet, .h5) instead of capturing; the scope is not opened.")(fn)
    fn = click.option("--points", default=None, callback=lambda c, p, v: _points(v),
                      help="Samples per channel to capture: 4k (default), 40k, 400k, 4M, 8M.")(fn)
    return fn


def _trace(ctx, get_scope, channel, points, from_path, wait):
    if from_path:
        if points is not None:
            raise ValueError("--points and --from don't go together")
        from .storage import load_capture_data

        return load_capture_data(from_path).channel(channel)
    scope = get_scope()
    if not scope._is_live():
        raise DsoError("scope is stopped (Run/Stop): analysis needs live data - start it with "
                       "metrideck raw \":RUNning ON\" or the Run/Stop key, or use --from a saved capture")
    if not scope.channel(channel).enabled:
        raise ValueError(f"CH{channel} is off; enable it first (metrideck set ch{channel} enabled=on)")
    return _live_capture(ctx, scope, points, wait).channel(channel)


def _event_dict(e) -> dict:
    return {"kind": e.kind, "index": e.index, "time": e.time, "width": e.width, "value": e.value}


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.argument("kind", type=click.Choice(tuple(_FINDER_KEYS), case_sensitive=False))
@click.argument("pairs", nargs=-1)
@click.option("--captures", default=1, show_default=True, type=click.IntRange(1),
              help="Repeat with fresh captures (rare events); stops at the first that has any.")
@_source_options
@command(lazy=True)
def find(ctx, get_scope, channel, kind, pairs, captures, points, from_path, wait):
    """Find events: metrideck find ch1 pulses width_lt=400u [polarity=either] [--points 400k] [--captures 10].

    Kinds and keys: pulses (width_lt, width_gt, polarity, level), gaps (longer_than, level),
    runts (low, high, polarity), outside (lo, hi), period_outliers (tol, expected, level).
    Exit 0 no events, 1 events found (or no usable signal), 2 error.
    """
    kind = kind.lower()
    kw = _pairs(pairs, _FINDER_KEYS[kind], kind)
    if from_path and captures > 1:
        raise ValueError("--captures needs live captures, not --from")
    for i in range(1, captures + 1):
        try:
            tr = _trace(ctx, get_scope, channel, points, from_path, wait)
        except NoTrigger as e:
            raise CheckFailed(channel, kind, None, 0, 0, f"no signal / no trigger: {e}") from e
        try:
            events = getattr(tr.find, kind)(**kw)
        except UnusableSignal as e:
            raise CheckFailed(channel, kind, None, 0, 0, f"no usable signal: {e}") from e
        if events:
            break
    n = len(events)
    where = f" in capture {i} of {captures}" if captures > 1 and n else ""
    data = {"channel": channel, "kind": kind, "count": n, "passed": n == 0, "captures": i,
            "events": [_event_dict(e) for e in events]}
    if not n:
        _emit(ctx, data, f"PASS  CH{channel}: no {kind} ({len(tr.volts)} pts @ {format_eng(tr.srate, 'Sa/s')}"
                         f", {captures} capture{'s' if captures > 1 else ''})")
        return
    lines = [f"FAIL  CH{channel}: {n} event{'s' if n != 1 else ''} ({kind}){where}"]
    for e in events[:20]:
        lines.append(f"  t = {format_eng(e.time, 's'):>10}  width {format_eng(e.width, 's'):>9}  "
                     f"value {format_eng(e.value, 'V')}")
    if n > 20:
        lines.append(f"  ... and {n - 20} more")
    _emit(ctx, data, "\n".join(lines))
    ctx.exit(1)


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.option("--window", default="hann", show_default=True, type=click.Choice(WINDOWS))
@click.option("--unit", default="dBV", show_default=True, type=click.Choice(UNITS))
@click.option("--peaks", "n_peaks", default=5, show_default=True, type=click.IntRange(1))
@click.option("--harmonics", default=5, show_default=True, type=click.IntRange(1), help="Harmonics in THD.")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save the spectrum as CSV.")
@_source_options
@command(lazy=True)
def spectrum(ctx, get_scope, channel, window, unit, n_peaks, harmonics, csv_path, points, from_path, wait):
    """Amplitude spectrum: strongest peaks and THD. metrideck spectrum ch1 [--points 400k] [--from rec.npz]."""
    tr = _trace(ctx, get_scope, channel, points, from_path, wait)
    sp = tr.spectrum(window=window, unit=unit)
    pk = sp.peaks(n_peaks, min_freq=sp.freq[1] / 2)
    try:
        thd = sp.thd(harmonics=harmonics)
    except ValueError:
        thd = None
    if csv_path:
        import numpy as np
        np.savetxt(csv_path, np.column_stack([sp.freq, sp.amplitude]), delimiter=",", fmt="%.9g",
                   header=f"freq,{unit}", comments="")
    data = {"channel": channel, "window": window, "unit": unit, "resolution": float(sp.freq[1]),
            "peaks": [[f, a] for f, a in pk], "thd": thd, "harmonics": harmonics}
    if csv_path:
        data["csv"] = csv_path
    au = "" if unit == "dBV" else unit
    lines = [f"CH{channel} spectrum ({window}, {format_eng(float(sp.freq[1]), 'Hz')} bins)"]
    for f, a in pk:
        lines.append(f"  {format_eng(f, 'Hz'):>12}  {a:8.2f} dBV" if unit == "dBV"
                     else f"  {format_eng(f, 'Hz'):>12}  {format_eng(a, au)}")
    lines.append(f"  THD ({harmonics} harmonics): " + ("n/a" if thd is None else f"{thd:.2f} %"))
    if csv_path:
        lines.append(f"  saved {csv_path}")
    _emit(ctx, data, "\n".join(lines))


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.argument("what", default="periods", type=click.Choice(("periods", "widths", "duty", "histogram")))
@click.option("--polarity", default="positive", show_default=True, type=click.Choice(("positive", "negative")),
              help="For widths: high or low pulses.")
@_source_options
@command(lazy=True)
def stats(ctx, get_scope, channel, what, polarity, points, from_path, wait):
    """Cycle statistics (period jitter, widths, duty) or a histogram of sample values."""
    tr = _trace(ctx, get_scope, channel, points, from_path, wait)
    if what == "histogram":
        edges, counts = tr.stats.histogram()
        centres = (edges[:-1] + edges[1:]) / 2
        data = {"channel": channel, "centres": centres.tolist(), "counts": counts.tolist()}
        nz = [(c, n) for c, n in zip(centres.tolist(), counts.tolist()) if n]
        lines = [f"CH{channel} histogram ({len(nz)} occupied bins of {format_eng(tr.count, 'V')})"]
        lines += [f"  {format_eng(c, 'V'):>10}  {n}" for c, n in nz[:40]]
        if len(nz) > 40:
            lines.append(f"  ... {len(nz) - 40} more (use --json)")
        _emit(ctx, data, "\n".join(lines))
        return
    try:
        st = (tr.stats.periods() if what == "periods" else tr.stats.widths(polarity) if what == "widths"
              else tr.stats.duty())
    except UnusableSignal as e:
        raise CheckFailed(channel, what, None, 0, 0, f"no usable signal: {e}") from e
    unit = "%" if what == "duty" else "s"
    d = {"count": st.count, "mean": st.mean, "std": st.std, "min": st.min, "max": st.max, "pk_pk": st.pk_pk}
    human = f"CH{channel} {what}: count={st.count}  " + "  ".join(
        f"{k}={format_eng(v, unit).replace(' ', '')}" for k, v in d.items() if k != "count")
    _emit(ctx, {"channel": channel, "what": what, **d}, human)


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.argument("item")
@click.argument("limits")
@click.option("--computed", is_flag=True, help="Compute from a captured waveform.")
@click.option("--enable", is_flag=True, help="Turn the channel on for this command only.")
@click.option("--wait", default=5.0, show_default=True, help="Seconds to wait for data/trigger.")
@command
def check(ctx, scope: Scope, channel, item, limits, computed, enable, wait):
    """Pass/fail: metrideck check ch1 freq 990..1010. Exit 0 pass, 1 fail (incl. no signal), 2 error."""
    low, high = parse_range(limits)
    with _Enabled(scope, channel, enable):
        r = scope.check(channel, item, low, high, computed=computed, timeout_s=wait)
    _emit(ctx, {"channel": r.channel, "item": r.item, "value": r.value, "low": r.low, "high": r.high,
                "passed": True},
          f"PASS  CH{channel} {r.item} = {_fmt_value(r.item, r.value)}  (limits {low:g}..{high:g})")


@main.command()
@click.argument("channel", callback=_channel_arg)
@click.argument("items", nargs=-1, required=True)
@click.option("--every", default=0.5, show_default=True, type=click.FloatRange(min=0), help="Seconds between readings.")
@click.option("--count", default=0, type=click.IntRange(min=0), help="Stop after N readings (0 = until Ctrl-C).")
@click.option("--computed", is_flag=True, help="Compute from captured waveforms.")
@command
def watch(ctx, scope: Scope, channel, items, every, count, computed):
    """Live readout for troubleshooting (Ctrl-C to stop)."""
    n = 0
    while count == 0 or n < count:
        m = scope.measure(channel, *items, computed=computed, invalid="none")
        stamp = time.strftime("%H:%M:%S")
        _emit(ctx, {"time": stamp, **m},
              f"{stamp}  " + "  ".join(f"CH{channel} {k}={_fmt_value(k, v)}" for k, v in m.items()))
        n += 1
        if count == 0 or n < count:
            time.sleep(every)


@main.command()
@click.argument("cmd")
@command
def raw(ctx, scope: Scope, cmd):
    """Send any SCPI command (metrideck raw ":TIMebase:SCALe?")."""
    reply = scope.raw(cmd)
    _emit(ctx, {"command": cmd, "reply": reply}, reply if reply is not None else "ok")


# ---- logging ----------------------------------------------------------------------------------------------

_LOG_CLIENT = "metrideck log"          # how the service, and the Library, see this program
# Every ScopeMeter model `datalog.sources` can read: the same table the meter layer drives from, so a model
# with a profile is a meter a log can take readings from. The 190 Series II is in it although the registry
# refuses to hold it (`MODELS[...].addable` is False): a log reaches it the way every other entry point does,
# through the running service's instrument list.
_LOG_METERS = (*PROFILES, "openlcr")
_LOG_METER_NAMES = ", ".join(MODELS[model].display_name for model in _LOG_METERS if model in MODELS)
_LOG_DURATION = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([hms]?)\s*")
_LOG_DURATION_S = {"h": 3600.0, "m": 60.0, "s": 1.0, "": 1.0}


def _log_duration(ctx: click.Context, param: click.Parameter, value: str | None) -> float | None:
    """`2h`, `90m`, `30s` or plain seconds, as seconds; refused here, before anything is opened."""
    if value is None:
        return None
    match = _LOG_DURATION.fullmatch(str(value))
    if not match:
        raise click.BadParameter(f"a duration is 2h, 90m, 30s or a number of seconds, not {value!r}",
                                 param_hint="--duration")
    return float(match.group(1)) * _LOG_DURATION_S[match.group(2)]


@contextlib.contextmanager
def _log_exit_codes(ctx: click.Context):
    """Map errors to exit codes without tracebacks, as the other commands do - except that the interrupt
    the log ends on is a normal end (exit 0, like `watch`): `LogRunner` has closed the files by then, so
    that is only true of an interrupt it re-raises, not of one before the first row."""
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


def _log_definition(ctx: click.Context, reads, every, duration, rows, waveform_every, name,
                    preset_file, triggers=()) -> LogDefinition:
    """What to log: the preset first, then what the command line says, then the defaults - validated once,
    here, before any instrument is named or opened. A reading its instrument does not have, an interval
    below 0.2 s or a preset that cannot be read is refused while nothing on the bench has been touched."""
    preset = LogDefinition.load_preset(preset_file) if preset_file else None
    chosen = {"name": preset.name if preset else "log",
              "readings": preset.readings if preset else (),
              "interval_s": preset.interval_s if preset else 1.0,
              "duration_s": preset.duration_s if preset else None,
              "max_rows": preset.max_rows if preset else None,
              "waveform_every": preset.waveform_every if preset else None,
              "triggers": preset.triggers if preset else ()}
    if name is not None:
        chosen["name"] = name
    if reads:
        chosen["readings"] = tuple(ReadingRef.parse(ref) for ref in reads)
    if every is not None:
        chosen["interval_s"] = every
    if duration is not None:
        chosen["duration_s"] = duration
    if rows is not None:
        chosen["max_rows"] = rows
    if waveform_every is not None:
        chosen["waveform_every"] = waveform_every
    if triggers:
        chosen["triggers"] = tuple(TriggerRule.parse(expr) for expr in triggers)
    return LogDefinition(**chosen)


def _resolve_log_instrument(ident: str, configured: dict[str, InstrumentConfig],
                            reported_box: list[dict[str, InstrumentConfig] | None]) -> InstrumentConfig:
    if ident == HANTEK.id:
        return HANTEK
    config = configured.get(ident)
    if config is None:
        if reported_box[0] is None:
            reported_box[0] = registry.service_reported(configured=configured.values())
        config = reported_box[0].get(ident)
    if config is None:
        model = ident if ident in MODELS and MODELS[ident].addable else "<model>"
        raise DsoError(f"no instrument named {ident!r} (configured: {', '.join(configured) or 'none'}); "
                       f"metrideck instruments add {model} COMx")
    if config.model not in _LOG_METERS and DRIVER_REGISTRY.get(config.model) is None:
        shown = MODELS[config.model].display_name if config.model in MODELS else config.model
        raise DsoError(f"log cannot read {ident} ({shown}): only the Hantek, a Fluke ScopeMeter, an OpenLCR "
                       f"({_LOG_METER_NAMES}), and instruments that have a description file")
    if not config.endpoint:
        raise DsoError(f"{ident} has no serial port in the instrument list: metrideck instruments "
                       f"add {config.model} COMx")
    return config


def _log_instruments(definition: LogDefinition) -> dict[str, InstrumentConfig]:
    """Every instrument the readings name, as the instrument list says it is, resolved before any of them
    is opened. A meter is reached through the service on the port it is configured on, so an instrument
    that is not in the list - or is not one the log can read - is a clear error, not a connection. An
    instrument only the running service reports (`registry.service_reported`) counts as named: that is the only
    way to a Fluke 190, which the list itself refuses to hold."""
    configured = {config.id: config for config in load_instruments()}
    reported_box: list[dict[str, InstrumentConfig] | None] = [None]
    wanted: dict[str, InstrumentConfig] = {}
    for ref in definition.readings:
        if ref.instrument not in wanted:
            wanted[ref.instrument] = _resolve_log_instrument(ref.instrument, configured, reported_box)
    return wanted


def _log_capture_instruments(definition: LogDefinition,
                             reading_instruments: dict[str, InstrumentConfig]) -> dict[str, InstrumentConfig]:
    """Extra capture-only instruments needed by cross-instrument correlation trigger rules."""
    configured = {config.id: config for config in load_instruments()}
    reported_box: list[dict[str, InstrumentConfig] | None] = [None]
    extra: dict[str, InstrumentConfig] = {}
    has_capturable_source = any((model := get_model(c.model)) and model.captures for c in reading_instruments.values())
    for rule in definition.triggers:
        if rule.action not in ("capture", "both"):
            continue
        target = rule.capture_instrument
        if target is None:
            if has_capturable_source:
                continue
            target = HANTEK.id
        if target in reading_instruments or target in extra:
            continue
        extra[target] = _resolve_log_instrument(target, configured, reported_box)
    return extra


_FAKE_LOG_METERS = ("fluke123", "openlcr")            # the meters `--fake` builds locally, in this program


def _log_check_instruments(ctx: click.Context, definition: LogDefinition,
                           instruments: dict[str, InstrumentConfig],
                           capture_instruments: dict[str, InstrumentConfig] | None = None) -> None:
    """What the resolved instruments say about the definition, checked before any of them is opened."""
    all_instruments = {**instruments, **(capture_instruments or {})}
    validate_log_definition(definition, models={ident: config.model for ident, config in all_instruments.items()})
    if not ctx.obj["fake"]:
        return
    for ident, config in all_instruments.items():
        if ident == HANTEK.id or config.model in _FAKE_LOG_METERS or DRIVER_REGISTRY.get(config.model) is not None:
            continue
        shown = MODELS[config.model].display_name if config.model in MODELS else config.model
        raise click.UsageError(f"--fake logs from this program's own simulated Fluke 123, which has no reading "
                               f"of {ident} ({shown}): leave --fake out to log the {shown} the service itself "
                               f"simulates", ctx)


@contextlib.contextmanager
def _log_source(ctx: click.Context, ident: str, config: InstrumentConfig):
    """One instrument of the log, opened for it and closed when the log ends."""
    o = ctx.obj
    if ident == HANTEK.id:
        scope = Scope.open(o["resource"], fake=o["fake"], strict=o["strict"],
                           timeout_ms=int(o["timeout"] * 1000), kind="client", share=True, service_only=True,
                           name=_LOG_CLIENT, wait_s=o["wait_scope"], on_wait=_waiting_notice("scope"))
        try:
            yield HantekSource(scope, ident)
        finally:
            scope.close()
        return
    if config.model == "openlcr":
        if o["fake"]:
            lcr_meter = OpenLCR.open(None, fake=True)
        else:
            lcr_meter = OpenLCR.connect(ident, kind="client", share=True, name=_LOG_CLIENT,
                                        wait_s=o["wait_scope"], on_wait=_waiting_notice(f"LCR ({ident})"),
                                        expect_port=config.port)
        try:
            yield OpenLcrSource(lcr_meter, ident)
        finally:
            lcr_meter.close()
        return
    described = DRIVER_REGISTRY.get(config.model)
    if described is not None and described.io is not None:
        with contextlib.closing(IoSource(open_io_driver(
                described.io, config.endpoint, fake=bool(o["fake"]), options=config.options_dict, instrument_id=ident,
                name=_LOG_CLIENT), ident)) as board:
            yield board
        return
    if described is not None:
        scpi_drv = DRIVER_REGISTRY.open_for_log(
            config.model,
            config.address or config.port,
            fake=bool(o["fake"]),
            options=config.options_dict,
            instrument_id=ident, name=_LOG_CLIENT,
        )
        try:
            yield ScpiScopeSource(scpi_drv, ident) if isinstance(scpi_drv, ScpiScopeBase) else ScpiProfileSource(scpi_drv, ident)
        finally:
            scpi_drv.close()
        return
    if o["fake"]:
        # `--fake` is this program's own simulated meter, and it simulates a Fluke 123: a simulated 190 is a
        # slot of the service (`METRIDECK_FAKE_FLUKE190`), which the path below reaches
        meter = Fluke123.connect(fake=True, fake_mode=_fake_mode())     # the simulator of its own
    else:
        # `Fluke123` is the meter layer's entry point, not a promise about the model: through the service the
        # link's profile is the model the hello reply named, so a Fluke 190 slot is driven as a 190
        meter = Fluke123.connect(ident, kind="client", share=True, name=_LOG_CLIENT, wait_s=o["wait_scope"],
                                 on_wait=_waiting_notice(f"meter ({ident})"), expect_port=config.port)
    try:
        yield FlukeSource(meter, ident)
    finally:
        meter.close()                                     # through the client: the meter ends at 1200 baud


def _echo_log_row(ctx: click.Context, row: dict, units: dict, sources: dict) -> None:
    """One committed row on stdout: the instant it was taken at, and each reading as its column."""
    if ctx.obj["json"]:
        out = {"row": row["row"], "time": row["time"], "elapsed_s": row["elapsed_s"],
               "values": {ref.column: value for ref, value in row["values"].items()},
               # always an array, empty when the row published nothing: one shape for whatever reads it
               "events": [{"kind": kind, **event} for kind, event in row["events"]]}
        click.echo(json.dumps(out, default=str))
        return
    cells = []
    for ref, value in row["values"].items():
        unit = units.get(ref.instrument, {}).get(ref.reading)
        if value is None:
            cells.append(f"{ref.column}=-")
        elif isinstance(sources.get(ref.instrument), IoSource):
            cells.append(f"{ref.column}={sources[ref.instrument].words(ref.reading, value)}")
        elif unit:
            cells.append(f"{ref.column}={format_eng(value, unit)}")
        else:                                       # a reading the instrument gives no unit for
            cells.append(f"{ref.column}={value:g}")
    click.echo(f"{row['time'][11:23]}  " + "  ".join(cells))


def _log_notice(kind: str, event: dict) -> None:
    """What the log had to say about a row, or about an instrument it could not reach: stderr, so that with
    `--json` stdout carries the rows and nothing else."""
    where = f"row {event['row']} " if event.get("row") is not None else ""
    what = event.get("reading") or event.get("instrument") or ""
    if kind == "waveform":
        click.echo(f"  waveform {where}-> {event.get('npz', '')}", err=True)
    elif kind == "bookmark":
        desc = event.get("label") or event.get("rule") or event.get("reason") or "triggered"
        val = event.get("value")
        detail = f"{desc} (value={val:g})" if isinstance(val, (int, float)) else str(desc)
        click.echo(f"  bookmark {where}{what}: {detail}", err=True)
    elif kind == "delay":
        click.echo(f"  late {where}by {event.get('late_s', 0):.1f} s", err=True)
    elif kind == "settings_change":
        click.echo(f"  settings {where}{what}: {', '.join(sorted(event.get('after', {})))}", err=True)
    else:
        click.echo(f"  warning {where}{what}: {event.get('reason', 'no reading')}", err=True)


def _run_log(ctx: click.Context, definition: LogDefinition, out_dir: Path | None,
             *, parquet: bool = False) -> None:
    """The run: open every instrument the readings name, log one row at a time, and close them all
    whatever happens in between - an `ExitStack`, so a later failure lets go of everything opened before
    it, and the meter's session always ends through its client."""
    from .config import DeskConfig        # the log and captures folders, as `trend download --log` does
    from .records.library import Library

    if parquet and not parquet_available():
        raise DsoError('Parquet export requires pyarrow. Install with: pip install "metrideck[parquet]"')

    settings = DeskConfig.load()
    folder = out_dir if out_dir is not None else settings.logs_dir
    started = pc_now()
    instruments = _log_instruments(definition)      # the service is asked about these names once, for all of
    extra_captures = _log_capture_instruments(definition, instruments)
    _log_check_instruments(ctx, definition, instruments, extra_captures)    # nothing is opened until all check out
    with contextlib.ExitStack() as stack:
        sources = {}
        for ident, config in instruments.items():
            sources[ident] = stack.enter_context(_log_source(ctx, ident, config))
        capture_sources = {}
        for ident, config in extra_captures.items():
            capture_sources[ident] = stack.enter_context(_log_source(ctx, ident, config))
        definition = with_the_names_known(definition, sources)
        units = header_units(definition, sources)      # from the models' tables: no instrument traffic
        writer = CsvLogWriter(folder, definition, sources, started=started, units=units)
        stack.callback(writer.close, "failed to start")
        library = Library(settings.captures_dir)
        group = {"id": writer.csv_path.stem, "started": started.isoformat(timespec="seconds"),
                 "instruments": list(dict.fromkeys([*sources, *capture_sources])), "log": str(writer.csv_path)}
        rows_done = 0

        def save_waveform(capture, instrument_settings, instrument, row, trigger=None) -> Waveform:
            notes = ""
            if isinstance(trigger, dict):
                label = trigger.get("label") or trigger.get("reading") or "trigger"
                rule = trigger.get("rule") or ""
                val = trigger.get("value")
                val_txt = f"value={val:g}" if isinstance(val, (int, float)) else ""
                parts = [p for p in (rule, val_txt) if p]
                notes = f"Correlated trigger: {label}" + (f" ({', '.join(parts)})" if parts else "")
            saved = library.save_capture(capture, name=f"{definition.name} row {row} {instrument}",
                                         notes=notes, settings=instrument_settings,
                                         client=_LOG_CLIENT, group=group)
            return Waveform(saved.npz, saved.warning)

        def row_reported(row: dict) -> None:
            nonlocal rows_done
            rows_done += 1
            _echo_log_row(ctx, row, units, sources)

        click.echo(f"logging {len(definition.readings)} readings from {', '.join(sources)} every "
                   f"{format_eng(definition.interval_s, 's')} to {writer.csv_path}", err=True)
        runner = LogRunner(definition, sources, writer, save_capture=save_waveform, on_row=row_reported,
                           on_notice=_log_notice, capture_sources=capture_sources or None)
        interrupted = False
        try:
            reason = runner.run()
        except KeyboardInterrupt:
            reason, interrupted = "interrupted", True     # the runner closed the log with that reason
    if reason.startswith("write error:"):
        click.echo(f"error: {reason} ({rows_done} rows written)", err=True)
        ctx.exit(2)
    if reason.startswith("failed:"):
        click.echo(f"error: {reason} ({rows_done} rows written)", err=True)
        ctx.exit(2)
    click.echo(f"{reason}: {rows_done} rows in {writer.csv_path}", err=True)
    if parquet and writer.csv_path.is_file():
        pq_path = export_log_parquet(writer.csv_path)
        click.echo(f"parquet: {pq_path}", err=True)
    if interrupted:
        ctx.exit(0)                                       # Ctrl-C ends a log the way it ends `watch`


@main.command()
@click.option("--read", "reads", metavar="INSTR:READING", multiple=True,
              help="One reading to log (hantek:ch1.freq, fluke123:A.main, fixture:t_board); repeat for more.")
@click.option("--every", type=click.FloatRange(min=0, min_open=True), default=None, metavar="S",
              help="Seconds between rows (default: 1, or the preset's).")
@click.option("--duration", callback=_log_duration, default=None, metavar="2h|90m|30s",
              help="Stop after this long: 2h, 90m, 30s.")
@click.option("--rows", type=int, default=None, metavar="N", help="Stop after N rows.")
@click.option("--waveform-every", "waveform_every", type=int, default=None, metavar="N",
              help="Save a waveform into the Library every N rows.")
@click.option("--trigger", "triggers", metavar="EXPR", multiple=True,
              help="Cross-instrument correlation rule, e.g. 'openlcr:primary<9e-6->both:hantek', "
                   "'fluke123:A.main>5->bookmark' or, for an I/O board, 'fixture:lid is open:bookmark'. Repeatable.")
@click.option("--parquet", is_flag=True,
              help="Also export the finished log to Apache Parquet (requires metrideck[parquet]).")
@click.option("--name", default=None, metavar="NAME", help="The log's name, in its file names (default: log).")
@click.option("--out", "out_dir", type=click.Path(file_okay=False), default=None, metavar="DIR",
              help="Where the log goes (default: the log folder, so the Library lists it).")
@click.option("--preset", "preset_file", type=click.Path(dir_okay=False), default=None, metavar="FILE",
              help="Start from a saved definition; the options here override it.")
@click.option("--save-preset", "save_preset", type=click.Path(dir_okay=False), default=None, metavar="FILE",
              help="Write the definition here and stop: no instrument is opened.")
@click.pass_context
def log(ctx: click.Context, reads, every, duration, rows, waveform_every, triggers, parquet, name, out_dir,
        preset_file, save_preset):
    """Log readings from one or more instruments until --duration or --rows, or Ctrl-C.

    One log is three files in --out (default: the log folder): a CSV with one row per reading set, a JSON
    sidecar and a JSONL event journal, all named <YYYY-mm-dd_HHMMSS>_<name>.<ext>. Each instrument is
    held for one row at a time and then given back, so other programs keep their turns with it.

    The definition - the readings, the cadence and the stop conditions - is checked before any instrument
    is opened, and can be saved with --save-preset to be started again with --preset.

    A log always goes through the scope service, so --direct is refused for it; --fake logs from the
    built-in simulated instruments instead.
    """
    with _log_exit_codes(ctx):
        if ctx.obj["direct"]:
            raise click.UsageError("log goes through the scope service, so --direct cannot be used with it",
                                   ctx)
        definition = _log_definition(ctx, reads, every, duration, rows, waveform_every, name, preset_file,
                                     triggers=triggers)
        if save_preset:
            definition.save_preset(save_preset)
            if ctx.obj["json"]:
                # stdout is for rows only, so a call that logs nothing leaves it empty
                click.echo(json.dumps({"preset": str(save_preset), "definition": definition.to_json()},
                                      default=str), err=True)
            else:
                click.echo(f"saved {save_preset}")
            return
        _run_log(ctx, definition, Path(out_dir) if out_dir else None, parquet=parquet)


# ---- the service and the instrument list ------------------------------------------------------------------

def _service_status() -> dict | None:
    """The running service's status (protocol 2 if it speaks it), or None. Starts none and takes no lock."""
    ep = launch.find_service()
    return None if ep is None else launch.fetch_status(ep, protocol=2)


def _status_line(ident: str, entry: dict) -> str:
    # a meter has a port and a state of its own; the Hantek has its USB state
    where, state = (entry["port"], entry["state"]) if "port" in entry else ("USB", entry["usb"])
    holder = entry.get("holder")
    engine = entry.get("outputs") if isinstance(entry.get("outputs"), dict) else {}
    board = entry.get("io") if isinstance(entry.get("io"), dict) else {}
    use = "free" if holder is None else f"held by {holder['name']} (PID {holder['pid']})"
    controlled = engine or board
    if holder is None and controlled.get("controller") is not None:
        use = f"controlled by {controlled.get('controller_name')} (PID {controlled.get('controller_pid')})"
    if entry.get("waiting"):
        use += f", {len(entry['waiting'])} waiting"
    notes = (["being removed"] if entry.get("retiring") else []) + ([entry["error"]] if entry.get("error") else [])
    notes += _outputs_notes(engine) + _board_notes(board)
    if board.get("note") and not entry.get("error"):            # (else that is the same)
        notes.append(board["note"])
    return f"{ident:<12} {where:<6} {state:<7} {use}" + (f"  ({'; '.join(notes)})" if notes else "")


def _board_notes(board: dict) -> list[str]:
    """Which outputs of an I/O board are, or may be, away from their safe values."""
    notes = []
    for o in board.get("outputs") or ():
        name, by = o.get("channel", "?"), f" by {o['responsible']}" if o.get("responsible") else ""
        state, asked = o.get("state"), o.get("asked")
        says = o.get("value") if state == "away" else asked
        if says is None or state != "away" and asked == o.get("safe"):
            continue
        says = f"{says if isinstance(says, str) else format(says, 'g')} {o.get('unit') or ''}".rstrip()
        if state == "sent":
            notes.append(f"{name} {says} (told; it cannot report itself){by}")
        elif state in ("away", "unknown"):
            notes.append(f"{name} {'may be ' if state == 'unknown' else ''}{says}{by}")
    return notes


def _outputs_notes(engine: dict) -> list[str]:
    """What a supply's or load's output engine says needs attention: what is on, may be, or waits for a person."""
    notes = []
    if engine.get("pending_stops"):
        notes.append("Safe State under way")
    elif engine.get("latched"):
        notes.append("after a Safe State: nothing goes on until `rearm`")
    for o in engine.get("outputs") or ():
        name, by = o.get("channel", "?"), f" by {o['responsible']}" if o.get("responsible") else ""
        owed = ": its OFF is not confirmed" if o.get("needs_off") else ""
        if o.get("state") == "on":
            notes.append(f"{name} ON{by}{owed}")
        elif (not o.get("reportable", True) or o.get("contradicted")) and o.get("last_command") is False and not o.get("uncertain") and (
                o.get("responsible") or o.get("needs_off")):
            notes.append(f"{name} OFF sent, not confirmed{', may still be ON' if owed else ''}: `confirm-off` once you "
                         "have looked")
        elif owed or o.get("state") == "unknown" and (o.get("last_command") or o.get("uncertain")):
            notes.append(f"{name} may be ON{by}{owed}")
    if engine.get("blocked"):
        notes.append(str(engine["blocked"]))
    return notes


def _status_without_a_service(ctx: click.Context) -> None:
    """Nobody looks after the I/O boards then, so what the last service could not make safe is said here."""
    from .service.boards import left_by_the_last_service
    from .service.endpoint import service_dir

    left: list[dict] = []
    try:
        left = left_by_the_last_service(service_dir())
    except (OSError, ValueError) as e:
        click.echo(f"warning: what the last service left on at I/O boards is not known, as its notes cannot be read: {e}",
                   err=True)
    if ctx.obj["json"]:
        click.echo(json.dumps({"instruments": {}, **({"io_left": left} if left else {})}))      # stdout stays JSON
    click.echo(_NOT_RUNNING, err=ctx.obj["json"])
    for b in left:
        click.echo(f"{b['model']} on {b['endpoint']}: {', '.join(b['outputs'])} may not be at the safe value, by the notes of "
                   "the last service, and nobody looks after it now. `metrideck safe` starts the service, and says what "
                   "became of it", err=ctx.obj["json"])


@main.command()
@click.pass_context
def status(ctx: click.Context):
    """Who is using each instrument, as the running MetriDeck service sees it (none is started)."""
    from .service import bench

    with _exit_codes(ctx):
        current = _service_status()
        if current is None:
            _status_without_a_service(ctx)
            return
        if "instruments" in current:
            data = {"instruments": current["instruments"]}
            data |= {key: current[key] for key in ("io_left", "unusable") if current.get(key)}
        else:
            hantek = {key: current.get(key) for key in ("usb", "resource", "holder", "waiting")}
            data = {"protocol": 1, "instruments": {HANTEK.id: hantek}}
            click.echo(_OLD_SERVICE_NOTICE, err=True)
        lines = [_status_line(*item) for item in data["instruments"].items()]
        lines += [f"{b['model']} on {b['endpoint']}: {', '.join(b['outputs'])} may not be at the safe value, and "
                  f"{bench.what_to_do(b)}" for b in data.get("io_left", ())]
        lines += [f"{ident} cannot be used: {why}" for ident, why in data.get("unusable", {}).items()]
        _emit(ctx, data, "\n".join(lines))


def _tell_service() -> None:
    """Have a running service read the instrument list again. The change is saved whether or not it can be told."""
    try:
        ep = launch.find_service()
        if ep is None:                              # none is running: the next one reads the new list when it starts
            return
        current = launch.fetch_status(ep, protocol=2)
        # an older service would take this hello for the scope's, and queue it for the scope's lock
        if current is not None and current.get("protocol", 1) >= 2:
            connection = RemoteTransport.connect(ep, name="metrideck instruments", share=True, protocol=2)
            try:
                connection.reload_instruments()
            finally:
                connection.close()
            return
    except (DsoError, OSError) as e:
        if str(e) == registry.RELOAD_LOCKED:        # it goes on with the old list, restart or no restart
            click.echo(f"warning: saved, but the running service's reload failed: {e}", err=True)
            return
        click.echo(f"warning: {e}", err=True)
    click.echo(_SAVED_NOTICE, err=True)


def _added(config: InstrumentConfig) -> str:
    models = all_models()
    name = models[config.model].display_name if config.model in models else config.model
    return f"added {config.id}: {name} on {config.endpoint}"


def _live_state(config: InstrumentConfig, live: dict) -> str:
    """The state the running service reports for this entry, or "unknown": no service, an older one, or one that
    has not read this entry."""
    entry = live.get(config.id)
    if entry is None:
        return "unknown"
    if config.id == HANTEK.id:
        return entry["usb"]
    expected = config.port or config.address
    return entry["state"] if (entry["model"], entry["port"]) == (config.model, expected) else "unknown"


@main.command()
@click.option("--fake", is_flag=True,
              help="Serve a simulated scope and Fluke meter instead of real instruments.")
@click.option("--idle-minutes", type=float, default=10.0, show_default=True,
              help="Stop after this long with no clients.")
@click.option("--no-tray", is_flag=True, help="Run headless, without the tray icon.")
@click.option("--status", "show_status", is_flag=True, help="Print the running service's status as JSON.")
@click.option("--stop", "stop_service", is_flag=True, help="Stop the running service.")
@click.option("--force", is_flag=True, help="With --stop: stop even with clients connected, or if a supply or load would stay on while "
                   "I/O boards go safe.")
@click.pass_context
def service(ctx: click.Context, fake, idle_minutes, no_tray, show_status, stop_service, force):
    """Run, query, or stop the background MetriDeck instrument service."""
    from .service import app as service_app

    argv: list[str] = ["--idle-minutes", str(idle_minutes)]
    if fake or ctx.obj["fake"]:
        argv.append("--fake")
    if no_tray:
        argv.append("--no-tray")
    if show_status:
        argv.append("--status")
    if stop_service:
        argv.append("--stop")
    if force:
        argv.append("--force")
    rc = service_app.main(argv)
    if rc:
        ctx.exit(rc)


@main.command("demo-script", hidden=True, context_settings={"ignore_unknown_options": True})
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def demo_script_command(ctx: click.Context, args: tuple[str, ...]):
    """What the demo of the packaged program starts (`desk/demo_script.py`)."""
    from .desk import demo_script

    ctx.exit(demo_script.main(list(args)))


@main.group()
def instruments():
    """The instruments MetriDeck knows: the Hantek, and the meters added here."""


def _instrument_json(config: InstrumentConfig) -> dict:
    row: dict = {"id": config.id, "model": config.model, "port": config.port}
    if config.address is not None:
        row["address"] = config.address
    if config.options:
        row["options"] = dict(config.options)
    return row


@instruments.command(name="list")
@click.pass_context
def instruments_list(ctx: click.Context):
    """The configured instruments, with their state in the running service."""
    with _exit_codes(ctx):
        configs = load_instruments()
        live = (_service_status() or {}).get("instruments", {})
        rows = [{**_instrument_json(config), "state": _live_state(config, live)} for config in configs]
        _emit(ctx, rows, "\n".join(
            f"{row['id']:<12} {row['model']:<16} {(row['port'] or row.get('address') or '-'):<22} {row['state']}"
            for row in rows
        ))


@instruments.command(name="add")
@click.argument("model")
@click.argument("port", required=False, default=None)
@click.option("--address", default=None, metavar="ADDR", help="TCP/VISA address (e.g. tcp://192.168.1.50:5025).")
@click.option("--option", "raw_options", multiple=True, metavar="KEY=VAL", help="Driver option (repeatable).")
@click.option("--id", "ident", metavar="ID", help="Its name for -i (default: the model, then model-2, ...).")
@click.pass_context
def instruments_add(ctx: click.Context, model, port, address, raw_options, ident):
    """Add an instrument: metrideck instruments add fluke123 COM6 (or --address tcp://host:5025)"""
    with _exit_codes(ctx):
        if port is None and address is None:
            raise click.UsageError("specify a COM port argument or --address", ctx)
        if port is not None and address is not None:
            raise click.UsageError(f"{port} and --address {address}: an instrument has one of them", ctx)
        opts: dict[str, object] = {}
        for item in raw_options:
            if "=" not in item:
                raise click.UsageError(f"invalid --option {item!r} (expected KEY=VAL)", ctx)
            k, v = item.split("=", 1)
            k = k.strip()
            v_str = v.strip()
            if v_str.lower() in ("true", "false"):
                opts[k] = v_str.lower() == "true"
            else:
                opts[k] = v_str
                with contextlib.suppress(ValueError):       # "00123" is no number: its zeros mean something
                    if str(number := int(v_str)) == v_str.removeprefix("+"):
                        opts[k] = number
                    continue
                with contextlib.suppress(ValueError):
                    if math.isfinite(number := float(v_str)):
                        opts[k] = number
        new = add_instrument(model, port, id=ident, address=address, options=opts or None)
        _emit(ctx, _instrument_json(new), _added(new))
        _tell_service()


def _somebody_can_answer() -> bool:
    return sys.stdin.isatty()


@instruments.command(name="remove")
@click.argument("ident", metavar="ID")
@click.option("--yes", is_flag=True, help="Do not ask, also if an I/O board cannot be reached and something may still be on there.")
@click.pass_context
def instruments_remove(ctx: click.Context, ident, yes):
    """Remove a configured instrument.

    An I/O board that can be reached is made safe then. If it cannot, and something may still be on there, this asks first:
    once it is removed, MetriDeck no longer makes it safe when it answers again."""
    from .service import bench

    with _exit_codes(ctx):
        if not yes and (left := bench.out_of_reach(ident)):
            why = (f"{ident} may not be at its safe value: {', '.join(left)}. MetriDeck has no contact with it, and once it is "
                   "removed, it no longer makes it safe when it answers again")
            if ctx.obj["json"] or not _somebody_can_answer():
                raise DsoError(f"{why}. To remove it all the same: metrideck instruments remove {ident} --yes")
            if not click.confirm(f"{why}. Remove it all the same?", err=True):
                raise DsoError(f"{ident} was not removed")
        remove_instrument(ident)
        _emit(ctx, {"removed": ident}, f"removed {ident}")
        _tell_service()


@instruments.command(name="forget")
@click.argument("endpoint", metavar="PORT_OR_ADDRESS")
@click.option("--model", help="Which one, if several have had that port.")
@click.pass_context
def instruments_forget(ctx: click.Context, endpoint, model):
    """Say that you have looked, and that what was left on at this port or address is off.

    Only for a supply, load or I/O board that is no longer in the instrument list, for example because it has another COM
    port now. MetriDeck switches nothing: it no longer says that something may still be on there."""
    from .service import bench

    with _exit_codes(ctx):
        forgotten = bench.forget(endpoint, "metrideck instruments", model)
        if not forgotten:
            raise DsoError(f"nothing is on record for {endpoint}" + (f" and {model}" if model else ""))
        _emit(ctx, {"forgotten": forgotten}, "\n".join(
            f"{f['model']} on {f['endpoint']}: {', '.join(f['outputs'])} noted as off" for f in forgotten))


@instruments.command(name="scan")
@click.option("--add", "add_found", is_flag=True, help="Add every meter found.")
@click.pass_context
def instruments_scan(ctx: click.Context, add_found):
    """Look for meters on the serial ports that no configured instrument is on."""
    with _exit_codes(ctx):
        found = registry.scan()
        rows = [{"model": f.model, "port": f.port, "identity": f.identity} for f in found]
        report = functools.partial(
            _emit, ctx, rows, "\n".join(f"{row['port']:<6} {row['model']:<9} {row['identity']}" for row in rows)
            or "no new instruments found")
        after_adding = add_found and ctx.obj["json"]        # a failed add must leave no JSON on stdout
        if not after_adding:
            report()
        added = []
        try:
            for f in found if add_found else ():
                added.append(add_instrument(f.model, f.port))
                if not ctx.obj["json"]:
                    click.echo(_added(added[-1]))
        finally:
            if added:                       # also when a later one could not be added
                _tell_service()
        if after_adding:
            report()


main.add_command(fluke)                          # Fluke ScopeMeters: metrideck fluke ...
main.add_command(lcr)                            # FNIRSI LC1020E (OpenLCR): metrideck lcr ...
main.add_command(drivers)                        # YAML profiles & metrideck.drivers plugins
main.add_command(meter)                          # Generic SCPI ScalarMeter CLI
main.add_command(psu)                            # Generic SCPI PowerStimulus CLI
main.add_command(load)                           # Generic SCPI ElectronicLoad CLI
main.add_command(io)                             # I/O boards by a description file: metrideck io ...
main.add_command(bench_safe)                     # one Safe State for all of these: metrideck safe
main.add_command(import_cmd, name="import")      # External waveform importer (.csv/.wfm/.bin)
main.add_command(mask)                            # A saved capture against a good one
main.add_command(run)                             # Test plans
main.add_command(report)                         # Excel report of saved records


if __name__ == "__main__":
    main()
