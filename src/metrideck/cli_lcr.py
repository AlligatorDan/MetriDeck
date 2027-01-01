"""FNIRSI LC1020E (OpenLCR) command-line interface: `metrideck lcr ...` and `-i openlcr` helpers."""
from __future__ import annotations

import contextlib
import csv
import functools
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click

from .errors import DsoError
from .instruments.openlcr import (
    SUPPORTED_FREQUENCIES,
    BatchSpec,
    OpenLCR,
)
from .instruments.openlcr.protocol import format_bias_arg, format_freq_arg, format_level_arg, format_range_arg
from .instruments.openlcr.workflows import meter_unit
from .instruments.registry import InstrumentConfig, load_instruments, normalize_port

_MODEL = "openlcr"
_PORT_ENV = "METRIDECK_LCR_PORT"
_NO_LCR = "no OpenLCR meter configured: metrideck instruments add openlcr COMx"


def _emit(ctx: click.Context, data: Any, text: str) -> None:
    if ctx.obj and ctx.obj.get("json"):
        click.echo(json.dumps(data, indent=2))
    else:
        click.echo(text)


def _command_name(ctx: click.Context) -> str:
    names = []
    cur: click.Context | None = ctx
    while cur is not None and cur.parent is not None:
        names.append(cur.info_name)
        cur = cur.parent
    return " ".join(["metrideck", *reversed(names)])


def _configured_lcrs() -> list[InstrumentConfig]:
    return [c for c in load_instruments() if c.model == _MODEL]


def _write_csv(path: Path, rows: list[list[Any]]) -> None:
    path = Path(path)
    if path.is_dir():
        raise ValueError(f"{path} is a directory, not a file")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"the folder {path.parent} does not exist")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            for r in rows:
                writer.writerow(["" if v is None else v for v in r])
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path = Path(path)
    if path.is_dir():
        raise ValueError(f"{path} is a directory, not a file")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"the folder {path.parent} does not exist")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise


def _connect(ctx: click.Context, config: InstrumentConfig, *, share: bool = False) -> OpenLCR:
    noticed: list[bool] = []

    def on_wait(holder: dict | None) -> None:
        if noticed:
            return
        noticed.append(True)
        click.echo(
            f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with "
            f"the LCR meter ({config.id})…" if holder else f"waiting for the LCR meter ({config.id})…",
            err=True,
        )

    return OpenLCR.connect(
        config.id,
        name=_command_name(ctx),
        wait_s=ctx.obj.get("wait_scope"),
        on_wait=on_wait,
        expect_port=config.port,
        share=share,
    )


def _resolve_target(ctx: click.Context) -> tuple[InstrumentConfig | None, str | None]:
    """Return `(service_config, direct_port)` for `metrideck lcr ...`."""
    direct = bool(ctx.obj.get("lcr_direct"))
    port = ctx.obj.get("lcr_port")
    selected: InstrumentConfig | None = ctx.obj.get("instrument")
    named = ctx.obj.get("instrument_name") is not None

    if named and selected is not None and selected.model != _MODEL:
        raise click.UsageError(f"-i must name an OpenLCR meter for the lcr commands, not {selected.id!r}", ctx)

    if direct:
        chosen_port = port or (selected.port if named and selected is not None else None)
        if not chosen_port:
            raise click.UsageError(
                f"no LCR port: give --port (for example: metrideck lcr --direct --port COM7 info) or set {_PORT_ENV}. "
                "--fake uses a simulated LCR meter instead.",
                ctx,
            )
        return None, chosen_port

    lcrs = _configured_lcrs()
    if port:
        wanted = normalize_port(port)
        if named and selected is not None:
            if selected.port and normalize_port(selected.port) == wanted:
                return selected, None
            raise click.UsageError(
                f"-i {selected.id} is on {selected.port}, but --port says {port}: leave one out, "
                f"or add --direct to open {port} itself",
                ctx,
            )
        match = next((c for c in lcrs if c.port == wanted), None)
        return (match, None) if match is not None else (None, port)

    if named and selected is not None:
        return selected, None

    if not lcrs:
        raise click.UsageError(
            f"{_NO_LCR} (or give --port, or set {_PORT_ENV}, to open a serial port directly; "
            "--fake uses a simulated LCR meter instead)",
            ctx,
        )
    if len(lcrs) > 1:
        raise click.UsageError(
            f"several OpenLCR meters are configured ({', '.join(c.id for c in lcrs)}): choose one with "
            "metrideck -i NAME lcr ...",
            ctx,
        )
    return lcrs[0], None


def _open(ctx: click.Context) -> OpenLCR:
    if ctx.obj.get("lcr_fake"):
        return OpenLCR.open(None, fake=True)
    config, direct_port = _resolve_target(ctx)
    if config is not None:
        ctx.obj["lcr_instrument_id"] = config.id
        return _connect(ctx, config)
    ctx.obj["lcr_instrument_id"] = _MODEL
    return OpenLCR.connect(direct=True, port=direct_port)


def open_instrument(ctx: click.Context, config: InstrumentConfig) -> OpenLCR:
    """Open an OpenLCR instrument chosen via global `-i NAME` (honouring `--fake` and `--direct`)."""
    if ctx.obj.get("fake"):
        return OpenLCR.open(None, fake=True)
    if ctx.obj.get("direct"):
        if not config.port:
            raise click.UsageError(f"{config.id} has no serial port configured", ctx)
        return OpenLCR.connect(direct=True, port=config.port)
    return _connect(ctx, config)


@contextlib.contextmanager
def _exit_codes(ctx: click.Context) -> Iterator[None]:
    try:
        yield
    except (click.ClickException, click.exceptions.Exit):
        raise
    except (DsoError, ValueError, OSError) as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(2)
    except KeyboardInterrupt:
        click.echo("interrupted", err=True)
        ctx.exit(130)
    except Exception as exc:  # noqa: BLE001
        click.echo(f"error: {type(exc).__name__}: {exc}", err=True)
        ctx.exit(2)


def _lcr_command(fn):
    @functools.wraps(fn)
    @click.pass_context
    def wrapper(ctx: click.Context, *args, **kwargs):
        with _exit_codes(ctx):
            with _open(ctx) as meter:
                fn(ctx, meter, *args, **kwargs)
    return wrapper


def _format_reading_line(r) -> str:
    val = "--" if r.value is None else f"{r.value:.6g} {r.unit}".strip()
    sec = "--" if r.sec_value is None else f"{r.sec_value:.6g} {r.sec_unit}".strip()
    z = "--" if r.z_ohm is None else f"{r.z_ohm:.6g} Ohm"
    th = "--" if r.theta_deg is None else f"{r.theta_deg:.4g} deg"
    return f"[{r.state}] {r.freq_hz} Hz  {r.param}={val}  {r.sec_param}={sec}  |Z|={z}  theta={th}"


@click.group()
@click.option(
    "--port",
    envvar=_PORT_ENV,
    metavar="PORT",
    help=f"Serial port of the OpenLCR meter, e.g. COM7 or /dev/ttyACM0 (default: ${_PORT_ENV}).",
)
@click.option("--direct", is_flag=True, help="Open the serial port directly, bypassing the MetriDeck service.")
@click.option("--fake", is_flag=True, help="Use the built-in simulated OpenLCR meter (no hardware).")
@click.pass_context
def lcr(ctx: click.Context, port: str | None, direct: bool, fake: bool) -> None:
    """Control a FNIRSI LC1020E (OpenLCR) LCR meter: metrideck lcr info"""
    from_cmdline = ctx.get_parameter_source("port") == click.core.ParameterSource.COMMANDLINE
    if ctx.obj.get("instrument_name") is not None and not from_cmdline:
        port = None
    ctx.obj["lcr_port"] = port
    ctx.obj["lcr_direct"] = bool(direct or ctx.obj.get("direct"))
    ctx.obj["lcr_fake"] = bool(fake or ctx.obj.get("fake"))


@lcr.command()
@_lcr_command
def info(ctx: click.Context, meter: OpenLCR) -> None:
    """Show OpenLCR identity, firmware, and active measurement configuration."""
    ident = meter.identity
    cfg = meter.config()
    err_code, err_msg = meter.check_error()
    data = {
        "identity": ident.to_dict(),
        "config": cfg.to_dict(),
        "error": {"code": err_code, "message": err_msg},
    }
    text = "\n".join([
        f"{ident.vendor} {ident.model} (serial {ident.serial}, {ident.firmware})",
        f"  freq={cfg.freq_hz} Hz ({'AUTO' if cfg.freq_auto else 'fixed'})  "
        f"level={cfg.level_v:g} V ({'AUTO' if cfg.level_auto else 'fixed'})  speed={cfg.speed}",
        f"  func={cfg.func}  sec={cfg.sec}  circuit={cfg.circuit}  range={cfg.range_mode}",
        f"  bias={'ON' if cfg.bias else 'OFF'} ({'AUTO' if cfg.bias_auto else 'manual'}, from={cfg.bias_from})",
        f"  error={err_code},{err_msg}",
    ])
    _emit(ctx, data, text)


@lcr.command()
@click.option("--stable", is_flag=True, help="Wait for a stabilized reading (MEAS:STAB?).")
@click.option("--next", "wait_next", is_flag=True, help="Wait for the next measurement frame (MEAS:NEXT?).")
@click.option("--timeout-ms", default=5000, show_default=True, type=int, help="Wait timeout in milliseconds.")
@_lcr_command
def measure(ctx: click.Context, meter: OpenLCR, stable: bool, wait_next: bool, timeout_ms: int) -> None:
    """Read one LCR measurement."""
    if stable and wait_next:
        raise ValueError("choose at most one of --stable and --next")
    if stable:
        reading = meter.measure_stable(timeout_ms=timeout_ms)
    elif wait_next:
        reading = meter.measure_next(timeout_ms=timeout_ms)
    else:
        reading = meter.measure()
    _emit(ctx, reading.to_dict(), _format_reading_line(reading))


@lcr.command()
@click.option("--interval", default=0.5, show_default=True, type=click.FloatRange(min=0), help="Seconds between readings.")
@click.option("--count", default=0, show_default=True, type=click.IntRange(min=0), help="Number of readings (0 = until Ctrl+C).")
@_lcr_command
def watch(ctx: click.Context, meter: OpenLCR, interval: float, count: int) -> None:
    """Continuously print live OpenLCR readings."""
    rows = []
    idx = 0
    while count <= 0 or idx < count:
        r = meter.measure()
        idx += 1
        if ctx.obj and ctx.obj.get("json"):
            rows.append(r.to_dict())
            click.echo(json.dumps(r.to_dict()))
        else:
            click.echo(f"{idx:>4}  {_format_reading_line(r)}")
        if count > 0 and idx >= count:
            break
        if interval > 0:
            time.sleep(interval)


@lcr.command(name="set")
@click.option("--freq", default=None, help="Test frequency: 100, 120, 1K, 10K, 100K, AUTO.")
@click.option("--level", default=None, help="AC level (V): 0.1, 0.3, 0.6, AUTO.")
@click.option("--speed", default=None, help="Speed: AUTO, PRECISE, SLOW, MED, FAST.")
@click.option("--func", default=None, help="Primary function: AUTO, R, C, L, Z.")
@click.option("--sec", default=None, help="Secondary parameter: AUTO, ESR, D, Q, THETA, X.")
@click.option("--circuit", default=None, help="Equivalent circuit: AUTO, SER, PAR.")
@click.option("--range", "range_mode", default=None, help="Range: AUTO, 100, 1K, 10K, 100K.")
@click.option("--bias", default=None, help="DC bias: 0, 1, AUTO.")
@click.option("--bias-from", default=None, help="Auto bias threshold: 1e-6, 1e-5, 1e-4, 1e-3.")
@click.option("--auto-all", is_flag=True, help="Reset all settings to AUTO first (AUTO:ALL).")
@_lcr_command
def set_(
    ctx: click.Context,
    meter: OpenLCR,
    freq: str | None,
    level: str | None,
    speed: str | None,
    func: str | None,
    sec: str | None,
    circuit: str | None,
    range_mode: str | None,
    bias: str | None,
    bias_from: str | None,
    auto_all: bool,
) -> None:
    """Configure OpenLCR measurement parameters and verify each write.

    The writes and their error checks run under one hold of the meter, so another client's command cannot land
    between a write and its `SYST:ERR?`. Each setting is read back, and one the meter set differently from what
    was asked (a frequency it rounds to one it has, say) is reported as a warning."""
    if not any([freq, level, speed, func, sec, circuit, range_mode, bias, bias_from, auto_all]):
        raise ValueError("specify at least one setting to change (see `metrideck lcr set --help`)")
    warnings: list[str] = []
    with meter.hold():
        if auto_all:
            meter.auto_all()
        if bias is not None and bias.strip().lower() in ("0", "off", "false"):
            _check_bias(warnings, bias, meter.set_bias(bias, bias_from=bias_from))
            bias = None
            bias_from = None
        if freq is not None:
            _check_freq(warnings, freq, meter.set_freq(freq))
        if level is not None:
            meter.set_level(level)
        if speed is not None:
            _check_token(warnings, "SPEED", speed.strip().upper(), meter.set_speed(speed))
        if func is not None:
            _check_token(warnings, "FUNC", func.strip().upper(), meter.set_func(func))
        if sec is not None:
            _check_token(warnings, "SEC", sec.strip().upper(), meter.set_sec(sec))
        if circuit is not None:
            _check_token(warnings, "CIRC", circuit.strip().upper(), meter.set_circuit(circuit))
        if range_mode is not None:
            _check_token(warnings, "RANGE", format_range_arg(range_mode), meter.set_range(range_mode))
        if bias is not None or bias_from is not None:
            if bias is None:                        # only where it comes from: AUTO stays AUTO
                now = meter.config()
                asked = "AUTO" if now.bias_auto else now.bias
            else:
                asked = bias
            _check_bias(warnings, asked, meter.set_bias(asked, bias_from=bias_from))
        cfg = meter.config()
        if level is not None:                       # at the end: a bias, for one, lowers the level
            _check_level(warnings, level, cfg.level_v)
    data = cfg.to_dict()
    text = json.dumps(data, indent=2)
    if warnings:
        data = {**data, "warnings": warnings}
        text += "".join(f"\nwarning: {line}" for line in warnings)
    _emit(ctx, data, text)


def _check_token(warnings: list[str], name: str, asked: str, got: str) -> None:
    """A setting read back as another token than the one asked for. AUTO is not compared: the meter answers
    with what AUTO chose."""
    if asked != "AUTO" and str(got).strip().upper() != asked:
        warnings.append(f"{name}: asked for {asked}, the meter has {got}")


def _check_freq(warnings: list[str], asked: object, got_hz: int) -> None:
    token = format_freq_arg(asked)
    if token == "AUTO":
        return
    hz = {"1K": 1000, "10K": 10000, "100K": 100000}.get(token) or int(token)
    if int(got_hz) != hz:
        warnings.append(f"FREQ: asked for {hz} Hz, the meter has {int(got_hz)} Hz")


def _check_level(warnings: list[str], asked: object, got_v: float) -> None:
    token = format_level_arg(asked)
    if token != "AUTO" and not math.isclose(float(token), float(got_v), abs_tol=1e-6):
        warnings.append(f"LEV: asked for {token} V, the meter has {float(got_v):g} V")


def _check_bias(warnings: list[str], asked: object, got_on: bool) -> None:
    token = format_bias_arg(asked)
    if token != "AUTO" and bool(got_on) != (token == "1"):
        warnings.append(f"BIAS: asked for {'on' if token == '1' else 'off'}, the meter has it "
                        f"{'on' if got_on else 'off'}")


@lcr.command()
@click.option(
    "--freqs",
    default=",".join(str(f) for f in SUPPORTED_FREQUENCIES),
    show_default=True,
    help="Comma-separated sweep frequencies (e.g. 100,120,1K,10K,100K).",
)
@click.option("--func", default="AUTO", show_default=True, help="Primary function (AUTO, R, C, L, Z).")
@click.option("--sec", default="ESR", show_default=True, help="Secondary parameter (AUTO, ESR, D, Q, THETA, X).")
@click.option("--circuit", default="SER", show_default=True, help="Circuit model (AUTO, SER, PAR).")
@click.option("--level", default=None, help="Optional AC level (0.1, 0.3, 0.6, AUTO).")
@click.option("--speed", default="MED", show_default=True, help="Measurement speed.")
@click.option("--bias", default=None, help="Optional DC bias (0, 1, AUTO).")
@click.option("--settle-ms", default=5000, show_default=True, type=int, help="Stabilization timeout per step (ms).")
@click.option("--no-preserve", is_flag=True, help="Do not restore initial meter settings after the sweep.")
@click.option("--name", default="LCR sweep", show_default=True, help="Sweep title for Library / Report.")
@click.option("--notes", default="", help="Optional notes.")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save sweep points to CSV.")
@click.option("--save", is_flag=True, help="Save sweep to the MetriDeck Library.")
@click.option("--xlsx", "xlsx_dir", type=click.Path(file_okay=False), help="Export Excel report with chart into DIR.")
@_lcr_command
def sweep(
    ctx: click.Context,
    meter: OpenLCR,
    freqs: str,
    func: str,
    sec: str,
    circuit: str,
    level: str | None,
    speed: str,
    bias: str | None,
    settle_ms: int,
    no_preserve: bool,
    name: str,
    notes: str,
    csv_path: str | None,
    save: bool,
    xlsx_dir: str | None,
) -> None:
    """Run an automated multi-frequency OpenLCR sweep (100 Hz - 100 kHz)."""
    freq_tokens = [tok.strip() for tok in freqs.split(",") if tok.strip()]
    if not freq_tokens:
        raise ValueError("--freqs must list at least one frequency")

    with meter.hold():          # one hold for the whole sweep and its restore, as the desk's sweep takes
        res = meter.sweep(
            freq_tokens,
            func=func,
            sec=sec,
            circuit=circuit,
            level=level,
            speed=speed,
            bias=bias,
            settle_ms=settle_ms,
            preserve=not no_preserve,
            name=name,
            notes=notes,
        )
    out_info: dict[str, Any] = res.to_dict()
    lines = [f"LCR sweep: {res.name} ({res.func}/{res.sec}, {res.circuit}, {res.level_v:g} V)"]
    for pt in res.points:
        val = "--" if pt.value is None else f"{pt.value:.6g} {pt.unit}".strip()
        sval = "--" if pt.sec_value is None else f"{pt.sec_value:.6g} {pt.sec_unit}".strip()
        lines.append(f"  {pt.freq_hz:>7} Hz  [{pt.state:<6}]  {pt.param}={val:<18}  {pt.sec_param}={sval}")
    if csv_path:
        _write_csv(Path(csv_path), res.to_csv_rows())
        out_info["csv"] = str(csv_path)
        lines.append(f"  saved {csv_path}")
    if save:
        from .config import DeskConfig
        from .records.library import Library

        lib = Library(DeskConfig.load().captures_dir)
        rec = lib.save_lcr_sweep(res, instrument=ctx.obj.get("lcr_instrument_id") or _MODEL)
        out_info["library"] = str(rec.path)
        lines.append(f"  library {rec.path}")
    if xlsx_dir:
        from .records.report import export_report

        folder = export_report([], name=res.name, sections={}, reports_dir=Path(xlsx_dir), lcr_sweeps=[res])
        out_info["report"] = str(folder)
        lines.append(f"  report {folder}")
    _emit(ctx, out_info, "\n".join(lines))


@lcr.command()
@click.option("--nominal", required=True, type=float, help="Nominal component value in --unit.")
@click.option("--unit", required=True, type=str, help="Unit of --nominal and of the limits (e.g. uF, nF, F, Ohm, kOhm, uH, H).")
@click.option("--param", default="AUTO", show_default=True, help="Expected primary param (AUTO, C, L, R, Z).")
@click.option("--tol-pct", default=None, type=float, help="Symmetric tolerance percentage around nominal (e.g. 5).")
@click.option("--tol-low", default=None, type=float, help="Explicit minimum passing value.")
@click.option("--tol-high", default=None, type=float, help="Explicit maximum passing value.")
@click.option("--sec-param", default=None, help="Optional secondary parameter check (ESR, D, Q, THETA, X).")
@click.option("--sec-max", default=None, type=float, help="Maximum passing secondary value (needs --sec-param).")
@click.option("--sec-min", default=None, type=float, help="Minimum passing secondary value (needs --sec-param).")
@click.option("--count", default=1, show_default=True, type=click.IntRange(min=1), help="Number of parts to log.")
@click.option("--manual", is_flag=True, help="Capture immediately via record_manual() instead of waiting for part changes.")
@click.option("--wait-ms", default=5000, show_default=True, type=int, help="Stabilization wait timeout (ms).")
@click.option("--timeout-s", default=30.0, show_default=True, type=float, help="Per-part timeout in auto mode (s).")
@click.option("--name", default="LCR batch", show_default=True, help="Batch name for Library / Report.")
@click.option("--notes", default="", help="Optional notes.")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save batch table to CSV.")
@click.option("--save", is_flag=True, help="Save batch to the MetriDeck Library.")
@click.option("--xlsx", "xlsx_dir", type=click.Path(file_okay=False), help="Export Excel report into DIR.")
@_lcr_command
def batch(
    ctx: click.Context,
    meter: OpenLCR,
    nominal: float,
    unit: str,
    param: str,
    tol_pct: float | None,
    tol_low: float | None,
    tol_high: float | None,
    sec_param: str | None,
    sec_max: float | None,
    sec_min: float | None,
    count: int,
    manual: bool,
    wait_ms: int,
    timeout_s: float,
    name: str,
    notes: str,
    csv_path: str | None,
    save: bool,
    xlsx_dir: str | None,
) -> None:
    """Log a batch of components (Part #1, Part #2, ...) with PASS/FAIL screening.

    Exit code 1 if a part did not pass. A batch that does not finish (error, Ctrl+C) still shows and saves the
    parts that were measured, and ends with the exit code of what stopped it."""
    try:
        base, scale = meter_unit(unit)
    except ValueError as exc:
        raise ValueError(f"--unit {exc}") from None
    spec = BatchSpec(
        nominal=nominal * scale,
        unit=base,
        param=param,
        tol_pct=tol_pct,
        tol_low=None if tol_low is None else tol_low * scale,
        tol_high=None if tol_high is None else tol_high * scale,
        sec_param=sec_param,
        sec_max=sec_max,
        sec_min=sec_min,
    )
    spec.bounds()  # fail fast before talking to the meter if tolerance is missing/invalid
    if (sec_max is not None or sec_min is not None) and (sec_param or "").strip().upper() in ("", "AUTO"):
        raise ValueError("--sec-max and --sec-min need --sec-param (ESR, D, Q, THETA or X): without it the limit "
                         "is compared with whichever secondary value the meter shows")
    session = meter.batch_session(spec, name=name, notes=notes, wait_stable_ms=wait_ms)
    stopped: BaseException | None = None
    try:
        for _ in range(count):
            if manual:
                session.record_manual()
            else:
                session.wait_next_part(timeout_s=timeout_s)
    except BaseException as exc:        # Ctrl+C too: what was measured is shown and saved first
        if not session.rows:
            raise
        stopped = exc
    res = session.result()
    out_info: dict[str, Any] = res.to_dict()
    out_info["summary"] = {
        "total": len(res.rows),
        "pass": res.pass_count,
        "fail": res.fail_count,
        "open": res.open_count,
    }
    lines = [f"LCR batch: {res.name} ({res.pass_count} PASS, {res.fail_count} FAIL, {res.open_count} OPEN)"]
    for row in res.rows:
        val = "--" if row.value is None else f"{row.value:.6g} {row.unit}".strip()
        lines.append(f"  {row.label:<10}  [{row.verdict:<4}]  {row.param}={val:<16}  {row.reason}")
    if stopped is not None:
        out_info["complete"] = False
        lines.append(f"  the batch did not finish: {len(res.rows)} of {count} parts measured")
    failed: list[Exception] = []        # one output that cannot be written does not cost the others

    def to_csv() -> None:
        _write_csv(Path(csv_path), res.to_csv_rows())
        out_info["csv"] = str(csv_path)
        lines.append(f"  saved {csv_path}")

    def to_library() -> None:
        from .config import DeskConfig
        from .records.library import Library

        lib = Library(DeskConfig.load().captures_dir)
        rec = lib.save_lcr_batch(res, instrument=ctx.obj.get("lcr_instrument_id") or _MODEL)
        out_info["library"] = str(rec.path)
        lines.append(f"  library {rec.path}")

    def to_report() -> None:
        from .records.report import export_report

        folder = export_report([], name=res.name, sections={}, reports_dir=Path(xlsx_dir), lcr_batches=[res])
        out_info["report"] = str(folder)
        lines.append(f"  report {folder}")

    for wanted, write in ((csv_path, to_csv), (save, to_library), (xlsx_dir, to_report)):
        if wanted:
            try:
                write()
            except Exception as exc:  # noqa: BLE001 - raised below, once the parts are out
                failed.append(exc)
    _emit(ctx, out_info, "\n".join(lines))
    for exc in failed[0 if stopped is not None else 1:]:
        click.echo(f"error: {exc}", err=True)
    if stopped is not None:
        raise stopped
    if failed:
        raise failed[0]
    if res.pass_count != len(res.rows):
        ctx.exit(1)


@lcr.command()
@click.argument("out", type=click.Path(dir_okay=False))
@click.option("--timeout-s", default=10.0, show_default=True, type=float, help="Transfer timeout (s).")
@_lcr_command
def screen(ctx: click.Context, meter: OpenLCR, out: str, timeout_s: float) -> None:
    """Save the OpenLCR screen (320x240 RGB565 BMP) to OUT."""
    path = Path(out)
    if path.suffix.lower() != ".bmp":
        path = path.with_name(path.name + ".bmp")
    bmp = meter.screenshot_bmp(timeout_s=timeout_s)
    _write_bytes_atomic(path, bmp)
    _emit(ctx, {"path": str(path), "bytes": len(bmp)}, f"saved {path} ({len(bmp)} bytes)")


@lcr.command(name="export")
@click.option("--kind", type=click.Choice(["log", "match", "hist"], case_sensitive=False), default="log",
              show_default=True, help="Onboard table to export.")
@click.option("--span", default=None, help="Optional HIST? span (1MIN, 10MIN, 1H, 6H, 24H, 7D).")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Optional CSV output path.")
@_lcr_command
def export_cmd(ctx: click.Context, meter: OpenLCR, kind: str, span: str | None, csv_path: str | None) -> None:
    """Export onboard LOG?, MATCH:LIST?, or HIST? records from the meter."""
    kind = kind.lower()
    if kind == "log":
        entries = [r.to_dict() for r in meter.export_log()]
    elif kind == "match":
        entries = meter.export_match()
    else:
        entries = meter.export_hist(span=span)
    if csv_path and entries:
        keys = list(entries[0].keys())
        _write_csv(Path(csv_path), [keys, *([e.get(k) for k in keys] for e in entries)])
    elif csv_path:
        _write_csv(Path(csv_path), [])
    data = {"kind": kind, "count": len(entries), "rows": entries, **({"csv": str(csv_path)} if csv_path else {})}
    _emit(ctx, data, f"exported {len(entries)} {kind} row(s)" + (f" -> {csv_path}" if csv_path else ""))
