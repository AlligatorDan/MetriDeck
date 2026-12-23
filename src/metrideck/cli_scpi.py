"""CLI commands for generic SCPI drivers & YAML profiles (`drivers`, `meter`, `psu`).

Headless with zero Qt/PySide6 imports. Supports both configured registry instruments (by ID)
and direct model names with `--fake` or `--address`/`--port`.
"""
from __future__ import annotations

import json
import time

import click

from .cli_fluke import _exit_codes
from .drivers.loader import REGISTRY
from .drivers.scpi_profile import ScpiProfileDriver
from .errors import DsoError
from .instruments import registry
from .instruments.models import all_models
from .units import format_eng


def _emit(ctx: click.Context, data: object, human: str) -> None:
    if (ctx.obj or {}).get("json"):
        click.echo(json.dumps(data, default=str))
    else:
        click.echo(human)


def _open_scpi_driver(
    ctx: click.Context,
    target: str,
    *,
    address: str | None = None,
    fake: bool = False,
) -> tuple[str, ScpiProfileDriver]:
    use_fake = bool(fake or (ctx.obj or {}).get("fake"))
    cfg = registry.find_instrument(target)
    inst_id: str | None = None
    if cfg is not None:
        inst_id = cfg.id
        model_id = cfg.model
        endpoint = address or cfg.address or cfg.port
        opts = cfg.options_dict
    else:
        reg = REGISTRY.get(target)
        if reg is None:
            known = ", ".join(sorted(REGISTRY.all()))
            raise DsoError(f"unknown instrument or driver {target!r} (SCPI drivers: {known})")
        model_id = target
        endpoint = address
        opts = {}
    drv = REGISTRY.open_driver(
        model_id,
        endpoint,
        fake=use_fake,
        options=opts,
        instrument_id=inst_id if address is None else None,
    )
    return model_id, drv


@click.group()
def drivers():
    """Inspect built-in, YAML-profile, and plugin instrument drivers."""


@drivers.command(name="list")
@click.pass_context
def drivers_list(ctx: click.Context):
    """List all registered YAML profiles and `metrideck.drivers` plugins."""
    with _exit_codes(ctx):
        rows = []
        for ident, reg in sorted(REGISTRY.all().items()):
            m = reg.model
            status = f"tested ({m.tested_firmware})" if m.tested_firmware else "protocol-compatible (untested)"
            archetype = (
                reg.profile.archetype
                if reg.profile
                else ("oscilloscope" if "waveform_source" in m.capabilities else "plugin")
            )
            rows.append({
                "id": ident,
                "display_name": m.display_name,
                "connection": m.connection,
                "archetype": archetype,
                "capabilities": sorted(m.capabilities),
                "tested_firmware": m.tested_firmware,
                "source": reg.source,
                "status": status,
            })
        lines = [
            f"{r['id']:<18} {r['archetype']:<15} {r['connection']:<6} {r['display_name']:<26} {r['status']}"
            for r in rows
        ]
        _emit(ctx, rows, "\n".join(lines) or "no drivers registered")


@click.group()
def meter():
    """Read measurements from SCPI bench multimeters (ScalarMeter profiles/plugins)."""


@meter.command(name="read")
@click.argument("target")
@click.option("--field", "fields", multiple=True, help="Reading field(s) to query (default: primary or all).")
@click.option("--function", "fn_name", default=None, help="Switch meter function first (e.g. VDC, VAC, RES, FREQ).")
@click.option("--address", default=None, help="Override connection address or serial port.")
@click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")
@click.pass_context
def meter_read(ctx: click.Context, target, fields, fn_name, address, fake):
    """Take one reading from a configured SCPI meter or profile."""
    with _exit_codes(ctx):
        _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
        try:
            if fn_name is not None:
                drv.set_function(fn_name)
            wanted = list(fields) if fields else (["primary"] if "primary" in drv.reading_fields else list(drv.reading_fields))
            results = {}
            human_parts = []
            for name in wanted:
                m = drv.read_measurement(name)
                results[name] = {
                    "value": m.value,
                    "unit": m.unit,
                    "mode": m.mode,
                    "overload": m.overload,
                }
                if m.overload:
                    human_parts.append(f"{name}=OL")
                elif m.value is None:
                    human_parts.append(f"{name}=-")
                elif m.unit:
                    human_parts.append(f"{name}={format_eng(m.value, m.unit)}")
                else:
                    human_parts.append(f"{name}={m.value:g}")
            _emit(ctx, {"instrument": target, "readings": results}, "  ".join(human_parts))
        finally:
            drv.close()


@meter.command(name="watch")
@click.argument("target")
@click.option("--field", "field_name", default="primary", show_default=True, help="Reading field to watch.")
@click.option("--interval", type=float, default=1.0, show_default=True, help="Seconds between readings.")
@click.option("--count", type=int, default=None, help="Stop after N readings.")
@click.option("--address", default=None, help="Override connection address or serial port.")
@click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")
@click.pass_context
def meter_watch(ctx: click.Context, target, field_name, interval, count, address, fake):
    """Continuously print readings from a SCPI meter."""
    with _exit_codes(ctx):
        _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
        taken = 0
        try:
            while count is None or taken < count:
                m = drv.read_measurement(field_name)
                taken += 1
                data = {"n": taken, "field": field_name, "value": m.value, "unit": m.unit, "overload": m.overload}
                if m.overload:
                    txt = f"[{taken}] {field_name}=OL"
                elif m.value is None:
                    txt = f"[{taken}] {field_name}=-"
                elif m.unit:
                    txt = f"[{taken}] {field_name}={format_eng(m.value, m.unit)}"
                else:
                    txt = f"[{taken}] {field_name}={m.value:g}"
                _emit(ctx, data, txt)
                if count is not None and taken >= count:
                    break
                if interval > 0:
                    time.sleep(interval)
        except KeyboardInterrupt:
            pass
        finally:
            drv.close()


@click.group()
def psu():
    """Control programmable SCPI DC power supplies (PowerStimulus profiles/plugins)."""


@psu.command(name="status")
@click.argument("target")
@click.option("--ch", "channel", default=None, help="Single channel to read (default: all channels).")
@click.option("--address", default=None, help="Override connection address or serial port.")
@click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")
@click.pass_context
def psu_status(ctx: click.Context, target, channel, address, fake):
    """Read voltage, current, power, and output state of a DC power supply."""
    with _exit_codes(ctx):
        _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
        try:
            chs = [channel] if channel else list(drv.channels or ("CH1",))
            rows = {}
            lines = []
            for ch in chs:
                r = drv.read_output(ch)
                rows[ch] = {
                    "voltage_v": r.voltage_v,
                    "current_a": r.current_a,
                    "power_w": r.power_w,
                    "output_on": r.output_on,
                    "voltage_set_v": r.voltage_set_v,
                    "current_set_a": r.current_set_a,
                }
                state = "ON" if r.output_on else ("OFF" if r.output_on is False else "?")
                v_txt = "-" if r.voltage_v is None else format_eng(r.voltage_v, "V")
                i_txt = "-" if r.current_a is None else format_eng(r.current_a, "A")
                lines.append(f"{ch}: {state}  {v_txt}  {i_txt}")
            _emit(ctx, {"instrument": target, "channels": rows}, "\n".join(lines))
        finally:
            drv.close()


@psu.command(name="set")
@click.argument("target")
@click.option("--ch", "channel", default="CH1", show_default=True, help="Supply channel.")
@click.option("--voltage", type=float, default=None, help="Voltage setpoint in volts.")
@click.option("--current", type=float, default=None, help="Current limit in amps.")
@click.option("--on/--off", "output_state", default=None, help="Enable or disable channel output.")
@click.option("--address", default=None, help="Override connection address or serial port.")
@click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")
@click.pass_context
def psu_set(ctx: click.Context, target, channel, voltage, current, output_state, address, fake):
    """Configure voltage, current limit, and/or output enable on a DC supply channel."""
    with _exit_codes(ctx):
        if voltage is None and current is None and output_state is None:
            raise click.UsageError("specify at least one of --voltage, --current, --on, or --off", ctx)
        _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
        try:
            if voltage is not None:
                drv.set_voltage(channel, voltage)
            if current is not None:
                drv.set_current(channel, current)
            if output_state is not None:
                drv.set_output(channel, output_state)
            r = drv.read_output(channel)
            data = {
                "instrument": target,
                "channel": channel,
                "voltage_v": r.voltage_v,
                "current_a": r.current_a,
                "output_on": r.output_on,
                "voltage_set_v": r.voltage_set_v,
                "current_set_a": r.current_set_a,
            }
            state = "ON" if r.output_on else ("OFF" if r.output_on is False else "?")
            v_txt = "-" if r.voltage_v is None else format_eng(r.voltage_v, "V")
            i_txt = "-" if r.current_a is None else format_eng(r.current_a, "A")
            _emit(ctx, data, f"{target} {channel}: {state}  {v_txt}  {i_txt}")
        finally:
            drv.close()


@psu.command(name="off")
@click.argument("target")
@click.option("--address", default=None, help="Override connection address or serial port.")
@click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")
@click.pass_context
def psu_off(ctx: click.Context, target, address, fake):
    """Force all channels of a DC supply into their declared safe state (outputs OFF)."""
    with _exit_codes(ctx):
        _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
        try:
            if drv.profile.archetype not in ("power_stimulus", "electronic_load"):
                raise DsoError(
                    f"{target!r} ({drv.profile.display_name}) is a {drv.profile.archetype}, not a power supply or load"
                )
            drv.safe_state()
            _emit(ctx, {"instrument": target, "safe_state": True}, f"{target}: safe state applied (outputs OFF)")
        finally:
            drv.close()


# ---- `-i <lan-scope>` command variants (`capture`, `measure`) ------------------------------------

def _open_lan_scope(ctx: click.Context, instrument: registry.InstrumentConfig):
    o = ctx.obj
    return REGISTRY.open_driver(
        instrument.model,
        instrument.address or instrument.port,
        fake=bool(o["fake"]),
        timeout_ms=int(o["timeout"] * 1000),
        options=instrument.options_dict,
        instrument_id=None if o["direct"] else instrument.id,
    )


def _scope_capture_variant(
    ctx: click.Context,
    instrument: registry.InstrumentConfig,
    *,
    csv_path=None,
    npz_path=None,
    out_path=None,
    storage_format="auto",
    plot_path=None,
    wait=5.0,
    points=None,
    **_extra,
):
    from .storage import resolve_storage_format, save_capture_data

    del wait
    data_target = out_path or npz_path
    use_fmt = "npz" if (npz_path and not out_path and storage_format == "auto") else storage_format
    # Pre-flight format validation BEFORE opening/capturing from scope (M2)
    if data_target:
        try:
            resolve_storage_format(use_fmt, points or 0, path_hint=data_target)
        except (ImportError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc

    drv = _open_lan_scope(ctx, instrument)
    try:
        cap = drv.capture(depth=points)
    finally:
        drv.close()
    saved_path: str | None = None
    actual_fmt: str | None = None
    notice: str | None = None
    if data_target:
        try:
            saved_p, actual_fmt, notice = save_capture_data(cap, data_target, fmt=use_fmt)
        except (ImportError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        saved_path = str(saved_p)
    if csv_path:
        cap.to_csv(csv_path)
    if plot_path:
        cap.plot(plot_path)
    summary = {
        "instrument": instrument.id,
        "model": instrument.model,
        "channels": sorted(cap.traces),
        "points": cap.points,
        "srate": next(iter(cap.traces.values())).srate if cap.traces else 0.0,
    }
    if saved_path:
        summary["saved"] = saved_path
        summary["storage_format"] = actual_fmt
    if notice:
        summary["notice"] = notice
    ch_txt = ", ".join(f"CH{c}" for c in summary["channels"])
    text = f"captured {instrument.id} ({ch_txt}): {cap.points} pts @ {format_eng(summary['srate'], 'Sa/s')}"
    if saved_path:
        text += f"\n  saved {saved_path} ({actual_fmt})"
    if notice:
        text += f"\n  note: {notice}"
    _emit(ctx, summary, text)


def _scope_measure_variant(
    ctx: click.Context,
    instrument: registry.InstrumentConfig,
    channel,
    items,
    *,
    computed=False,
    enable=False,
    **_extra,
):
    del computed
    drv = _open_lan_scope(ctx, instrument)
    try:
        if enable:
            drv.set_channel(channel, enabled=True)
        cap = drv.capture(channels=[channel])
        try:
            results = {item: drv.measure(channel, item, capture_obj=cap) for item in items}
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        drv.close()
    lines = [f"CH{channel} {k} = {'--' if v is None else f'{v:g}'}" for k, v in results.items()]
    _emit(ctx, results, "\n".join(lines))


SCPI_SCOPE_VARIANTS = {
    "capture": _scope_capture_variant,
    "measure": _scope_measure_variant,
}


@click.command("import")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option("--name", default=None, help="Capture name in the Library (defaults to file stem).")
@click.option("--notes", default="", help="Notes saved to the Library sidecar.")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["auto", "csv", "rigol-wfm", "tek-wfm", "siglent-bin", "lecroy-trc"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Input waveform format (auto-detected from magic bytes / extension).",
)
@click.option(
    "--storage",
    "storage_format",
    type=click.Choice(["auto", "npz", "parquet", "hdf5"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Storage backend used when saving into the Library.",
)
@click.option(
    "--captures-dir",
    type=click.Path(file_okay=False),
    default=None,
    help="Override the Library captures folder.",
)
@click.pass_context
def import_cmd(
    ctx: click.Context,
    file: str,
    name: str | None,
    notes: str,
    fmt: str,
    storage_format: str,
    captures_dir: str | None,
) -> None:
    """Import an external oscilloscope capture (.csv, .wfm, .bin) into the MetriDeck Library."""
    from pathlib import Path

    from .desk.config import DeskConfig
    from .desk.library import Library
    from .importers import ImportFormatError, import_capture

    src = Path(file)
    try:
        imported = import_capture(src, format=fmt)
    except (ImportFormatError, OSError, ValueError) as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(2)
        return

    lib_dir = Path(captures_dir) if captures_dir else Path(DeskConfig.load().captures_dir)
    lib = Library(lib_dir)
    try:
        rec = lib.save_capture(
            imported.capture,
            name=name or src.stem,
            notes=notes,
            settings=imported.settings,
            client="metrideck import",
            storage_format=storage_format,
        )
    except (ImportError, ValueError, OSError) as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(2)
        return

    first_tr = next(iter(imported.capture.traces.values()), None)
    srate = first_tr.srate if first_tr is not None else 0.0
    payload = {
        "saved": str(rec.data_file),
        "sidecar": str(rec.sidecar),
        "name": rec.name,
        "format": imported.format,
        "storage_format": rec.storage_format,
        "channels": rec.channels,
        "points": rec.points,
        "srate": srate,
        "settings": imported.settings,
    }
    if rec.warning:
        payload["warning"] = rec.warning
    ch_txt = ", ".join(f"CH{c}" for c in rec.channels)
    lines = [
        f"imported {src.name} ({imported.format}) -> {rec.data_file}",
        f"  {ch_txt}: {rec.points} pts @ {format_eng(srate, 'Sa/s')} [{rec.storage_format}]",
    ]
    if rec.warning:
        lines.append(f"  warning: {rec.warning}")
    _emit(ctx, payload, "\n".join(lines))


__all__ = ["SCPI_SCOPE_VARIANTS", "all_models", "drivers", "import_cmd", "meter", "psu"]
