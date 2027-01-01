"""CLI commands for generic SCPI drivers & YAML profiles (`drivers`, `meter`, `psu`, `load`).

Headless with zero Qt/PySide6 imports. Supports both configured registry instruments (by ID)
and direct model names with `--fake` or `--address`/`--port`.
"""
from __future__ import annotations

import contextlib
import json
import logging
import time
from collections.abc import Iterator
from typing import Any

import click
from click.core import ParameterSource

from .cli_fluke import CliError, _exit_codes, saying_what_was_saved
from .drivers.loader import REGISTRY
from .drivers.protocols import SafeStateResult
from .drivers.scpi_profile import LOAD_INPUT, ScpiProfileDriver, checked_safe_state_results
from .errors import DsoError, SafeStateError
from .instruments import registry
from .instruments.models import all_models
from .units import format_eng

log = logging.getLogger(__name__)


def _emit(ctx: click.Context, data: object, human: str) -> None:
    if (ctx.obj or {}).get("json"):
        click.echo(json.dumps(data, default=str))
    else:
        click.echo(human)


@contextlib.contextmanager
def _supply_or_load(ctx: click.Context, target: str, archetypes: tuple[str, ...], *, address: str | None,
                    fake: bool) -> Iterator[ScpiProfileDriver]:
    """Open it for one command. If the command fails or is interrupted, what it switched on goes off again."""
    _model_id, drv = _open_scpi_driver(ctx, target, address=address, fake=fake)
    with drv if hasattr(drv, "__exit__") else contextlib.closing(drv) as opened:
        profile = getattr(opened, "profile", None)
        if profile is not None and profile.archetype not in archetypes:
            names = {"power_stimulus": "power supply", "electronic_load": "load", "scalar_meter": "meter"}
            wanted = " or ".join(names[a] for a in archetypes)
            raise DsoError(f"{target!r} ({profile.display_name}) is a {names[profile.archetype]}, not a {wanted}")
        yield opened


def _everything_off(ctx: click.Context, target: str, *, address: str | None, fake: bool) -> None:
    """Safe State: every output off now, whoever controls the instrument, and say what became of each. An output
    that may still be on is an error (exit code 2). Nothing is switched on or changed again until `rearm`."""
    done: tuple | None = None
    close_error = ""
    try:
        with _supply_or_load(ctx, target, ("power_stimulus", "electronic_load"), address=address,
                             fake=fake) as drv:
            profile = getattr(drv, "profile", None)
            channels = profile.switches if profile is not None else getattr(drv, "channels", ())
            error = None
            try:
                reported = drv.safe_state()
            except SafeStateError as e:
                reported = e.results
                if not reported:
                    raise
                error = e
            results = checked_safe_state_results(reported, channels)
            if error is not None and not any(r.outcome == "failed" for r in results):
                raise error
            done = (profile, results, getattr(getattr(drv, "last_stop", None), "record_error", "") or "")
    except DsoError as exc:
        if done is None:
            raise
        close_error = str(exc)      # closing failed after the Safe State: its result is still what counts
    profile, results, record_error = done
    record_error = record_error or close_error
    notes = [f"{target} stays off until `metrideck {_group_of(profile)} rearm {target}`."]
    if record_error:
        notes.append(f"{target}: the Safe State could not be put on record ({record_error}): a restarted service "
                     "would not know of it.")
    _report_off(ctx, target, results, key="safe_state", extra={"record_error": record_error or None}, notes=notes)


def _say_what_to_confirm(target: str, results) -> None:
    """Outputs only a person can confirm off: nothing changes until somebody has looked and said they are off."""
    for r in results:
        if r.outcome == "unconfirmed":
            click.echo(f"{target} {r.channel} is not confirmed off by the instrument: once you have looked, "
                       f"`metrideck psu confirm-off {target} --ch {r.channel}`; nothing changes until then.", err=True)


def _group_of(profile) -> str:
    return "load" if profile is not None and profile.archetype == "electronic_load" else "psu"


def _report_off(ctx: click.Context, target: str, results, *, key: str, extra: dict | None = None,
                notes: list[str] = ()) -> None:
    """Each output's outcome, then `notes` and what only a person can confirm off (`to_confirm`), all of it
    before a failure is raised."""
    texts = {"confirmed": "OFF (confirmed)", "unconfirmed": "OFF sent, not confirmed by the instrument: look at it"}
    lines = [f"{target} {r.channel}: " + texts.get(r.outcome, f"may still be ON: {r.detail}") for r in results]
    failed = [r.channel for r in results if r.outcome == "failed"]
    to_confirm = [r.channel for r in results if r.outcome == "unconfirmed"]
    _emit(ctx, {"instrument": target, key: not failed, "outputs": {r.channel: r.outcome for r in results},
                "to_confirm": to_confirm, **(extra or {})}, "\n".join(lines))
    for note in notes:
        click.echo(note, err=True)
    _say_what_to_confirm(target, results)
    if failed:
        raise DsoError(f"{target}: {', '.join(failed)} may still be ON")


def _all_off(ctx: click.Context, target: str, archetype: str, *, address: str | None, fake: bool) -> None:
    """An ordinary OFF of every output, one by one (no Safe State: nothing is latched)."""
    with _supply_or_load(ctx, target, (archetype,), address=address, fake=fake) as drv:
        results = []
        profile = getattr(drv, "profile", None)
        switches = (profile.switches if profile is not None
                    else ("input",) if archetype == "electronic_load" else tuple(drv.channels))
        for ch in switches:
            try:
                if archetype == "electronic_load":
                    drv.set_input(False)
                else:
                    drv.set_output(ch, False)
            except DsoError as e:
                results.append(SafeStateResult(ch, "failed", str(e)))
                continue
            results.append(SafeStateResult(ch, "unconfirmed"))
        state = getattr(drv, "output_state", None)
        if state is not None:       # once all of them have been sent: one may have come on again since its turn
            try:
                seen = getattr(drv.status(measure=False), "error", None) is None
            except DsoError:
                seen = False                        # what was known before that says nothing about now
            for i, r in enumerate(results):
                on = state(r.channel).on if seen else None
                if on is not None and r.outcome != "failed":
                    results[i] = (SafeStateResult(r.channel, "failed", "it reads ON again after its OFF") if on
                                  else SafeStateResult(r.channel, "confirmed"))
    _report_off(ctx, target, results, key="off")


def _rearm(ctx: click.Context, target: str, archetype: str, *, address: str | None, fake: bool) -> None:
    with _supply_or_load(ctx, target, (archetype,), address=address, fake=fake) as drv:
        drv.rearm()
        waiting = [o.channel for o in drv.view().outputs if o.needs_off and o.needs_word()]
    text = f"{target}: may be switched on and changed again"
    if waiting:
        text += (f", once {', '.join(waiting)} {'is' if len(waiting) == 1 else 'are'} confirmed off "
                 f"(`metrideck psu confirm-off {target} --ch {waiting[0]}`)")
    _emit(ctx, {"instrument": target, "rearmed": True, "to_confirm": waiting}, text)


def _confirm_off(ctx: click.Context, target: str, channel: str, *, address: str | None, fake: bool) -> None:
    with _supply_or_load(ctx, target, ("power_stimulus",), address=address, fake=fake) as drv:
        drv.acknowledge_off(channel)
    _emit(ctx, {"instrument": target, "channel": channel, "acknowledged_off": True},
          f"{target} {channel}: noted as off (it cannot report itself)")


def _state_text(on: bool | None) -> str:
    return "UNKNOWN" if on is None else ("ON" if on else "OFF")


def _connection_options(fn):
    fn = click.option("--fake", is_flag=True, help="Use the deterministic in-memory simulator.")(fn)
    return click.option("--address", default=None, help="Override connection address or serial port.")(fn)


def _channel_option(**kwargs):
    return click.option("--ch", "--channel", "channel", **kwargs)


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
    described = REGISTRY.get(model_id)
    if described is not None and described.io is not None:
        raise DsoError(f"{target!r} ({described.io.display_name}) is an I/O board: use metrideck io")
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
            if reg.io is not None:
                archetype, status = "io", "described by its file"
            elif reg.profile is not None:
                archetype = reg.profile.archetype
            else:
                archetype = "oscilloscope" if "waveform_source" in m.capabilities else "plugin"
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
@click.option("--interval", type=click.FloatRange(min=0), default=1.0, show_default=True, help="Seconds between readings.")
@click.option("--count", type=click.IntRange(min=1), default=None, help="Stop after N readings.")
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


def _owed_off(drv: Any, ch: str) -> tuple[dict[str, bool], str]:
    """Whether an OFF of this output was asked for and is not confirmed, as of the last look: for its JSON, and in
    words. Nothing for a plugin that knows nothing of that."""
    view = getattr(drv, "last_view", None)
    if view is None:
        return {}, ""
    o = view.output(ch)
    said = "its OFF is not confirmed" + ("" if o.state == "on" else ", it may still be ON")
    return {"needs_off": o.needs_off}, f"  ({said})" if o.needs_off else ""


def _read_supply(drv: ScpiProfileDriver, ch: str) -> tuple[dict[str, Any], str, str | None]:
    """One channel's JSON, its line of text, and the error if it could not be read: whether it is on is told
    all the same."""
    try:
        r = drv.read_output(ch)
    except DsoError as e:
        state = getattr(drv, "output_state", None)
        on = None if state is None else state(ch).on
        owed, said = _owed_off(drv, ch)
        return ({"output_on": on, **owed, "error": str(e)}, f"{ch}: {_state_text(on)}{said}  could not be read: {e}",
                str(e))
    owed, said = _owed_off(drv, ch)
    data = {
        "voltage_v": r.voltage_v,
        "current_a": r.current_a,
        "power_w": r.power_w,
        "output_on": r.output_on,
        "voltage_set_v": r.voltage_set_v,
        "current_set_a": r.current_set_a,
        **owed,
    }
    v_txt = "-" if r.voltage_v is None else format_eng(r.voltage_v, "V")
    i_txt = "-" if r.current_a is None else format_eng(r.current_a, "A")
    return data, f"{ch}: {_state_text(r.output_on)}  {v_txt}  {i_txt}{said}", None


def _read_switch(drv: Any, ch: str) -> tuple[dict[str, Any], str, str | None]:
    """A switch-only output (CH3 of an SPD3303X) is never read back: what is known of it, and why not more."""
    state = getattr(drv, "output_state", None)
    on, may_be_on = None, True
    if state is not None:
        known = state(ch)
        on, may_be_on = known.on, known.may_be_on
    said = "may be ON" if on is None and may_be_on else _state_text(on)
    owed, unconfirmed = _owed_off(drv, ch)
    return ({"output_on": on, "may_be_on": bool(may_be_on), "reportable": False, **owed},
            f"{ch}: {said}  (it cannot report itself: look at it){unconfirmed}", None)


@psu.command(name="status")
@click.argument("target")
@_channel_option(default=None, help="Single channel to read (default: all channels).")
@_connection_options
@click.pass_context
def psu_status(ctx: click.Context, target, channel, address, fake):
    """Read voltage, current, power, and output state of a DC power supply."""
    with _exit_codes(ctx), _supply_or_load(ctx, target, ("power_stimulus",), address=address, fake=fake) as drv:
        profile = getattr(drv, "profile", None)
        switch_only = set(getattr(profile, "switch_only_channels", ()))
        every = list(profile.switches) if profile is not None else list(drv.channels or ("CH1",))
        named = {c.casefold(): c for c in every}
        chs = [named.get(channel.strip().casefold(), channel)] if channel else every
        if switch_only & set(chs):
            with contextlib.suppress(Exception):
                drv.view()                              # what the engine knows now, for the switch-only ones
        rows = {ch: _read_switch(drv, ch) if ch in switch_only else _read_supply(drv, ch) for ch in chs}
        _emit(ctx, {"instrument": target, "channels": {ch: data for ch, (data, _line, _error) in rows.items()}},
              "\n".join(line for _data, line, _error in rows.values()))
        failed = [f"{ch}: {error}" for ch, (_data, _line, error) in rows.items() if error is not None]
        if failed:
            raise DsoError("; ".join(failed))


def _change_supply(ctx: click.Context, target: str, channel: str, *, voltage: float | None = None,
                   current: float | None = None, on: bool | None, address: str | None, fake: bool) -> None:
    with _supply_or_load(ctx, target, ("power_stimulus",), address=address, fake=fake) as drv:
        profile = getattr(drv, "profile", None)
        named = {c.casefold(): c for c in (*(profile.switches if profile is not None else ()), *(drv.channels or ()))}
        channel = named.get(channel.strip().casefold(), channel)
        switch_only = channel in getattr(profile, "switch_only_channels", ())
        if switch_only and voltage is None and current is None and on is not None:
            drv.set_output(channel, on)
            _emit(ctx, {"instrument": target, "channel": channel, "output_on": None, "sent": "ON" if on else "OFF"},
                  f"{target} {channel}: {'ON' if on else 'OFF'} sent (the instrument cannot report it)")
            return
        if hasattr(drv, "apply_output"):
            # one request, also an OFF with settings: the OFF goes first, whatever becomes of the settings, and they
            # are not set if it turns out that it did not take
            drv.apply_output(channel, volts=voltage, amps=current, on=on)
        else:                                   # a plugin with only the PowerStimulus methods
            if on is False:
                drv.set_output(channel, False)
            if voltage is not None:
                drv.set_voltage(channel, voltage)
            if current is not None:
                drv.set_current(channel, current)
            if on:
                drv.set_output(channel, True)
        data, line, error = _read_supply(drv, channel)
        if error is not None:
            raise DsoError(line)
        _emit(ctx, {"instrument": target, "channel": channel, **data}, f"{target} {line}")


@psu.command(name="set")
@click.argument("target")
@_channel_option(default="CH1", show_default=True, help="Supply channel.")
@click.option("--voltage", type=float, default=None, help="Voltage setpoint in volts.")
@click.option("--current", type=float, default=None, help="Current limit in amps.")
@click.option("--on/--off", "output_state", default=None, help="Enable or disable channel output.")
@_connection_options
@click.pass_context
def psu_set(ctx: click.Context, target, channel, voltage, current, output_state, address, fake):
    """Configure voltage, current limit, and/or output enable on a DC supply channel.

    --off is sent before the settings, --on after them and only if they were accepted."""
    with _exit_codes(ctx):
        if voltage is None and current is None and output_state is None:
            raise click.UsageError("specify at least one of --voltage, --current, --on, or --off", ctx)
        _change_supply(ctx, target, channel, voltage=voltage, current=current, on=output_state, address=address,
                       fake=fake)


@psu.command(name="on")
@click.argument("target")
@_channel_option(default="CH1", show_default=True, help="Supply channel.")
@_connection_options
@click.pass_context
def psu_on(ctx: click.Context, target, channel, address, fake):
    """Switch one output on, with the settings it has. It stays on when the command ends."""
    with _exit_codes(ctx):
        _change_supply(ctx, target, channel, on=True, address=address, fake=fake)


@psu.command(name="off")
@click.argument("target")
@_channel_option(default=None, help="Single channel to switch off (default: all, as `psu safe` does).")
@_connection_options
@click.pass_context
def psu_off(ctx: click.Context, target, channel, address, fake):
    """Switch outputs off: one channel, or every one (an ordinary OFF; `psu safe` is the Safe State)."""
    with _exit_codes(ctx):
        if channel is None:
            _all_off(ctx, target, "power_stimulus", address=address, fake=fake)
        else:
            _change_supply(ctx, target, channel, on=False, address=address, fake=fake)


@psu.command(name="safe")
@click.argument("target")
@_connection_options
@click.pass_context
def psu_safe(ctx: click.Context, target, address, fake):
    """Safe State: switch every output off now and have the supply confirm it.

    It does not wait for another program that controls the supply: that program's control ends. Nothing is switched
    on or changed again until `psu rearm`. Exit code 2 if an output may still be on."""
    with _exit_codes(ctx):
        _everything_off(ctx, target, address=address, fake=fake)


@psu.command(name="rearm")
@click.argument("target")
@_connection_options
@click.pass_context
def psu_rearm(ctx: click.Context, target, address, fake):
    """Allow the supply to be switched on and changed again after a Safe State."""
    with _exit_codes(ctx):
        _rearm(ctx, target, "power_stimulus", address=address, fake=fake)


@psu.command(name="confirm-off")
@click.argument("target")
@_channel_option(required=True, help="An output that cannot report itself (such as CH3 of an SPD3303X).")
@_connection_options
@click.pass_context
def psu_confirm_off(ctx: click.Context, target, channel, address, fake):
    """Say, having looked at the supply, that an output which cannot report itself is off (after OFF was sent).
    Until then the program that switched it on still answers for it, and others cannot take control."""
    with _exit_codes(ctx):
        _confirm_off(ctx, target, channel, address=address, fake=fake)


@click.group()
def load():
    """Control programmable SCPI electronic loads (ElectronicLoad profiles/plugins)."""


def _emit_load(ctx: click.Context, target: str, drv: ScpiProfileDriver) -> None:
    try:
        r = drv.read_input()
    except DsoError as e:
        state = getattr(drv, "output_state", None)
        on = None if state is None else state().on
        owed, said = _owed_off(drv, LOAD_INPUT)
        _emit(ctx, {"instrument": target, "input_on": on, **owed, "error": str(e)},
              f"{target}: {_state_text(on)}{said}  could not be read: {e}")
        raise
    owed, said = _owed_off(drv, LOAD_INPUT)
    values = [(r.voltage_v, "V"), (r.current_a, "A"), (r.power_w, "W")]
    _emit(ctx, {"instrument": target, "input_on": r.input_on, "mode": r.mode, "level_set": r.level_set,
                "voltage_v": r.voltage_v, "current_a": r.current_a, "power_w": r.power_w, **owed},
          f"{target}: {_state_text(r.input_on)}  {r.mode}  "
          + "  ".join("-" if value is None else format_eng(value, unit) for value, unit in values) + said)


def _change_load(ctx: click.Context, target: str, *, mode: str | None = None, level: float | None = None,
                 on: bool | None, address: str | None, fake: bool) -> None:
    with _supply_or_load(ctx, target, ("electronic_load",), address=address, fake=fake) as drv:
        if hasattr(drv, "apply_input"):
            drv.apply_input(mode=mode, level=level, on=on)      # (one request, as for a supply)
        else:                                   # a plugin with only the ElectronicLoad methods
            if on is False:
                drv.set_input(False)
            if mode is not None:
                drv.set_mode(mode)
            if level is not None:
                drv.set_level(level)
            if on:
                drv.set_input(True)
        _emit_load(ctx, target, drv)


@load.command(name="status")
@click.argument("target")
@_connection_options
@click.pass_context
def load_status(ctx: click.Context, target, address, fake):
    """Read voltage, current, power, mode, level and input state of an electronic load."""
    with _exit_codes(ctx), _supply_or_load(ctx, target, ("electronic_load",), address=address, fake=fake) as drv:
        _emit_load(ctx, target, drv)


@load.command(name="set")
@click.argument("target")
@click.option("--mode", default=None, help="CC, CV, CR or CP.")
@click.option("--level", type=float, default=None, help="Level in the mode's unit: A, V, ohms or W.")
@click.option("--on/--off", "input_state", default=None, help="Switch the load's input on or off.")
@_connection_options
@click.pass_context
def load_set(ctx: click.Context, target, mode, level, input_state, address, fake):
    """Set mode and level, and/or switch the input.

    A load that is on changes mode with its input off and is switched on again once both are set."""
    with _exit_codes(ctx):
        if mode is None and level is None and input_state is None:
            raise click.UsageError("specify at least one of --mode, --level, --on, or --off", ctx)
        _change_load(ctx, target, mode=mode, level=level, on=input_state, address=address, fake=fake)


@load.command(name="on")
@click.argument("target")
@_connection_options
@click.pass_context
def load_on(ctx: click.Context, target, address, fake):
    """Switch the input on, with the mode and level it has. It stays on when the command ends."""
    with _exit_codes(ctx):
        _change_load(ctx, target, on=True, address=address, fake=fake)


@load.command(name="off")
@click.argument("target")
@_connection_options
@click.pass_context
def load_off(ctx: click.Context, target, address, fake):
    """Switch the input off and have the load confirm it (an ordinary OFF; `load safe` is the Safe State)."""
    with _exit_codes(ctx):
        _all_off(ctx, target, "electronic_load", address=address, fake=fake)


@load.command(name="safe")
@click.argument("target")
@_connection_options
@click.pass_context
def load_safe(ctx: click.Context, target, address, fake):
    """Safe State: switch the input off now and have the load confirm it, whoever controls the load.

    Nothing is switched on or changed again until `load rearm`. Exit code 2 if it may still be on."""
    with _exit_codes(ctx):
        _everything_off(ctx, target, address=address, fake=fake)


@load.command(name="rearm")
@click.argument("target")
@_connection_options
@click.pass_context
def load_rearm(ctx: click.Context, target, address, fake):
    """Allow the load to be switched on and changed again after a Safe State."""
    with _exit_codes(ctx):
        _rearm(ctx, target, "electronic_load", address=address, fake=fake)


# ---- `-i <scpi-scope>` command variants (`capture`, `measure`) ------------------------------------

def _open_scpi_scope(ctx: click.Context, instrument: registry.InstrumentConfig):
    o = ctx.obj
    return REGISTRY.open_driver(
        instrument.model,
        instrument.address or instrument.port,
        fake=bool(o["fake"]),
        timeout_ms=int(o["timeout"] * 1000),
        options=instrument.options_dict,
        instrument_id=None if o["direct"] else instrument.id,
    )


def _was_given(ctx: click.Context, option: str) -> bool:
    return ctx.get_parameter_source(option) is ParameterSource.COMMANDLINE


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

    if _was_given(ctx, "wait"):
        raise CliError(f"--wait: MetriDeck does not wait for the trigger of {instrument.id}: without a new record it "
                         "downloads the one that the scope has. Leave --wait out")
    data_target = out_path or npz_path
    use_fmt = "npz" if (npz_path and not out_path and storage_format == "auto") else storage_format
    # Pre-flight format validation BEFORE opening/capturing from scope (M2)
    if data_target:
        try:
            resolve_storage_format(use_fmt, points or 0, path_hint=data_target)
        except (ImportError, ValueError) as exc:
            raise CliError(str(exc)) from exc

    drv = _open_scpi_scope(ctx, instrument)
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
            raise CliError(str(exc)) from exc
        saved_path = str(saved_p)
    files = {"saved": saved_path} if saved_path else {}
    with saying_what_was_saved(files):
        if csv_path:
            cap.to_csv(csv_path)
            files["csv"] = str(csv_path)
        if plot_path:
            cap.plot(plot_path)
            files["plot"] = str(plot_path)
    summary = {
        "instrument": instrument.id,
        "model": instrument.model,
        "channels": sorted(cap.traces),
        "points": cap.points,
        "srate": next(iter(cap.traces.values())).srate if cap.traces else 0.0,
        "triggered": cap.triggered,
        "fresh": cap.fresh,
    }
    summary.update(files)
    if saved_path:
        summary["storage_format"] = actual_fmt
    if notice:
        summary["notice"] = notice
    ch_txt = ", ".join(f"CH{c}" for c in summary["channels"])
    text = f"captured {instrument.id} ({ch_txt}): {cap.points} pts @ {format_eng(summary['srate'], 'Sa/s')}"
    if not cap.triggered:
        text += "  (NOT triggered)"
    if cap.fresh is False:
        text += ("\n  warning: not a new record: the scope is stopped, or waits for a trigger, and this is the one "
                 "that it had")
    elif cap.fresh is None:
        text += f"\n  {cap.freshness_label}"
    if saved_path:
        text += f"\n  saved {saved_path} ({actual_fmt})"
    text += "".join(f"\n  saved {path}" for kind, path in files.items() if kind != "saved")
    if notice:
        text += f"\n  note: {notice}"
    _emit(ctx, summary, text)


def _switch_off_again(drv, instrument_id: str, channel: int) -> bool:
    """Undo `--enable`. A failure is said and answered with False, so that it does not hide an earlier error."""
    try:
        drv.set_channel(channel, enabled=False)
        if drv.channel_enabled(channel):
            raise DsoError("the scope still reports it on")
    except BaseException as exc:
        click.echo(f"error: CH{channel} of {instrument_id} was off before and may still be on: "
                   f"{str(exc) or type(exc).__name__}", err=True)
        if not isinstance(exc, Exception):
            raise
        return False
    return True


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
    if _was_given(ctx, "computed"):
        raise CliError(f"--computed: the values of {instrument.id} are always computed from the samples. "
                         "Leave --computed out")
    drv = _open_scpi_scope(ctx, instrument)
    restored = True
    try:
        was_off = enable and not drv.channel_enabled(channel)
        try:
            if was_off:
                drv.set_channel(channel, enabled=True)
            cap = drv.capture(channels=[channel])
            try:
                results = {item: drv.measure(channel, item, capture_obj=cap) for item in items}
            except ValueError as exc:
                raise CliError(str(exc)) from exc
        finally:
            if was_off:
                restored = _switch_off_again(drv, instrument.id, channel)
    finally:
        drv.close()
    lines = [f"CH{channel} {k} = {'--' if v is None else f'{v:g}'}" for k, v in results.items()]
    _emit(ctx, results, "\n".join(lines))
    if channel in cap.traces and cap.traces[channel].clipped:
        click.echo(f"warning: CH{channel} is clipped, so it has no voltage values: change V/div or the offset", err=True)
    if cap.fresh is False:
        click.echo("warning: not a new record: the scope is stopped, or waits for a trigger, and this is the one that "
                   "it had", err=True)
    if not restored:
        ctx.exit(2)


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

    from .config import DeskConfig
    from .records.library import Library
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
        "notes": list(imported.notes),
    }
    if rec.warning:
        payload["warning"] = rec.warning
    ch_txt = ", ".join(f"CH{c}" for c in rec.channels)
    lines = [
        f"imported {src.name} ({imported.format}) -> {rec.data_file}",
        f"  {ch_txt}: {rec.points} pts @ {format_eng(srate, 'Sa/s')} [{rec.storage_format}]",
    ]
    lines += [f"  note: {note}" for note in imported.notes]
    if rec.warning:
        lines.append(f"  warning: {rec.warning}")
    _emit(ctx, payload, "\n".join(lines))


__all__ = ["SCPI_SCOPE_VARIANTS", "all_models", "drivers", "import_cmd", "load", "meter", "psu"]
