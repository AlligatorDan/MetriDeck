"""An I/O board on the command line: `metrideck io ...`, and `metrideck safe`, the Safe State of the whole bench.

A real board is reached through the MetriDeck service. `io try` alone opens the port itself, for somebody who is still
writing the description file: it asks and shows, and switches nothing.

Exit codes as for the rest of `metrideck`: 0, or 2 for any error, a refused value and an output that may not be safe."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import click

from .auxio.driver import IoDriver, open_io_driver, open_running_board
from .auxio.link import open_link
from .auxio.profile import IoProfile, load_io_profile
from .auxio.sim import SimBoard, VirtualClock
from .auxio.stream import open_stream
from .auxio.types import BoardLink, ErrorEntry, IoView, OutputView, Reading, Value, shown
from .cli_fluke import _exit_codes
from .drivers.loader import REGISTRY
from .drivers.protocols import SafeStateResult
from .errors import DsoError, ExchangeFailed, SafeStateError
from .instruments.models import all_models
from .instruments.registry import find_instrument, load_instruments, normal_endpoint
from .outputs.wire import to_wire
from .service import launch
from .service.bench import BenchResult, ask_the_service

_fake = click.option("--fake", is_flag=True, help="A simulated board, made from the description file.")


@click.group()
def io():
    """Use I/O boards: relays, fans, sensors on a microcontroller or a Raspberry Pi, by a description file."""


# ---- helpers ----------------------------------------------------------------------------------------------------
def _as_json(ctx: click.Context) -> bool:
    return bool((ctx.obj or {}).get("json"))


def _emit(ctx: click.Context, data: object, human: str) -> None:
    click.echo(json.dumps(data, default=str) if _as_json(ctx) else human)


def _is_fake(ctx: click.Context, fake: bool) -> bool:
    return bool(fake or (ctx.obj or {}).get("fake"))


def _open(ctx: click.Context, target: str, fake: bool) -> IoDriver:
    """The board of that name, to change something; for `--fake` also a description file's id."""
    config, name = find_instrument(target), f"metrideck io {ctx.info_name}"
    model = target if config is None else config.model
    registration = REGISTRY.get(model)
    if registration is None or registration.io is None:
        known = registration.model if registration is not None else all_models().get(model)
        if known is not None:
            raise DsoError(f"{target!r} is a {known.display_name}, not an I/O board")
        if config is not None:
            raise DsoError(f"{target!r} is a {model!r}, and there is no description file for that, or it cannot be read "
                           "(`metrideck io try FILE` says what is wrong with a file)")
        boards = [c.id for c in load_instruments() if (r := REGISTRY.get(c.model)) is not None and r.io is not None]
        raise DsoError(f"no instrument named {target!r} (I/O boards: {', '.join(boards) or 'none'})")
    return open_io_driver(registration.io, None if config is None else config.endpoint, fake=_is_fake(ctx, fake),
                          options={} if config is None else config.options_dict,
                          instrument_id=None if config is None else config.id, name=name)


def _open_to_look(ctx: click.Context, target: str, fake: bool) -> IoDriver:
    """To look at a board, or to make it safe. The running service may still have one that the instrument list and the
    description file no longer have, or not like that: it can be reached all the same."""
    try:
        return _open(ctx, target, fake)
    except (DsoError, ValueError) as exc:
        running = None if _is_fake(ctx, fake) else open_running_board(target, name=f"metrideck io {ctx.info_name}")
        if running is None:
            raise
        click.echo(f"This is {target} on {running.where}, as the running service has it. To change something: {exc}",
                   err=True)
        return running


def _with_unit(value: Value | None, unit: str) -> str:
    return f"{shown(value)} {unit}".rstrip()


def _pairs(given: tuple[str, ...]) -> dict[str, str]:
    pairs = {}
    for text in given:
        name, equals, value = text.partition("=")
        if not equals or not name.strip():
            raise ValueError(f"{text!r}: expected NAME=VALUE")
        if name.strip() in pairs:
            raise ValueError(f"{name.strip()} is given twice")
        pairs[name.strip()] = value.strip()
    return pairs


def _when(at: float) -> str:
    today = time.strftime("%Y-%m-%d") == time.strftime("%Y-%m-%d", time.localtime(at))
    return time.strftime("%H:%M:%S" if today else "%Y-%m-%d %H:%M:%S", time.localtime(at))


# ---- looking ----------------------------------------------------------------------------------------------------
def _output_line(out: OutputView, width: int) -> str:
    if out.state == "sent":
        now = f"{_with_unit(out.asked, out.unit)} (told; it cannot report itself)"
    elif out.value is None:
        now = "unknown" if out.asked is None else f"unknown (last told: {_with_unit(out.asked, out.unit)})"
    else:
        now = _with_unit(out.value, out.unit)
    by = f"   set by {out.responsible}" if out.responsible else ""
    return f"  {out.channel:<{width}}  {now:<12}  safe: {_with_unit(out.safe, out.unit)}{by}"


def _status_lines(name: str, profile: IoProfile, where: str, view: IoView) -> list[str]:
    contact = {"open": "connected", "closed": "not connected", "lost": "NO CONTACT"}[view.contact]
    control = f"controlled by {view.controller_name}" if view.controller else "nobody controls it"
    width = max(map(len, (*profile.outputs, *profile.inputs)), default=0)
    lines = [f"{name}: {profile.display_name}, {where}, {contact}, {control}"]
    lines += [_output_line(out, width) for out in view.outputs]
    lines += [f"  {r.channel:<{width}}  {r}" for r in view.inputs]
    if view.outputs:
        lines.append(f"By its file, it goes safe by itself after {view.timeout_s:g} s without contact (`metrideck io check` "
                     "tries that)" if view.goes_safe_by_itself
                     else "Stays on if this PC fails: the board has no timer of its own")
    if view.note:
        lines.append(view.note)
    if view.last_error is not None:
        many = "1 error" if view.error_count == 1 else f"{view.error_count} errors, the last"
        lines.append(f"{many} at {_when(view.last_error.last_at)}: {_about(view.last_error)} "
                     f"(metrideck io errors {name})")
    return lines


def _about(e: ErrorEntry) -> str:
    return f"{e.wanted}: {e.why}" if e.wanted and e.wanted not in e.why else e.why



@io.command()
@click.argument("target")
@_fake
@click.pass_context
def status(ctx: click.Context, target: str, fake: bool) -> None:
    """Ask the board for everything: outputs, inputs, who controls it, and what happens if this PC fails."""
    with _exit_codes(ctx), _open_to_look(ctx, target, fake) as drv:
        view = drv.status()
        _emit(ctx, to_wire(view), "\n".join(_status_lines(target, drv.profile, drv.where, view)))
        if view.contact != "open":
            why = f" ({view.last_error.why})" if view.last_error is not None else ""
            raise DsoError(f"{target}: no contact with the board{why}")


@io.command()
@click.argument("target")
@click.argument("channels", nargs=-1, required=True)
@_fake
@click.pass_context
def read(ctx: click.Context, target: str, channels: tuple[str, ...], fake: bool) -> None:
    """Read inputs or outputs. A fault, such as an open probe, is shown and is an error (exit code 2)."""
    with _exit_codes(ctx), _open_to_look(ctx, target, fake) as drv:
        for channel in channels:
            drv.profile.channel(channel)            # all of them, before the first is read
        found = {channel: drv.read(channel) for channel in channels}
        _emit(ctx, {"instrument": target, "readings": {name: to_wire(r) for name, r in found.items()}},
              "\n".join(f"{target} {name}: {r}" for name, r in found.items()))
        if bad := [name for name, r in found.items() if r.value is None]:
            raise DsoError(f"no value of {', '.join(bad)}")


@io.command()
@click.argument("target")
@_fake
@click.pass_context
def errors(ctx: click.Context, target: str, fake: bool) -> None:
    """What went wrong with the board lately: the last 100 errors, the newest at the bottom."""
    with _exit_codes(ctx), _open_to_look(ctx, target, fake) as drv:
        entries = drv.errors()
        lines = []
        for e in entries:
            about = _about(e)
            parts = [_when(e.last_at), about if e.channel in about else f"{e.channel}: {about}"]
            parts += [f"[sent: {e.sent}]"] if e.sent else []
            parts += [f"[received: {e.received}]"] if e.received else []
            parts += [f"{e.count} times since {_when(e.at)}"] if e.count > 1 else []
            lines.append("  ".join(parts))
        _emit(ctx, {"instrument": target, "errors": to_wire(entries)}, "\n".join(lines) or f"{target}: no errors")


# ---- changing ---------------------------------------------------------------------------------------------------
@io.command(name="set", context_settings={"ignore_unknown_options": True})      # a value may be -5
@click.argument("target")
@click.argument("output")
@click.argument("value")
@_fake
@click.pass_context
def set_(ctx: click.Context, target: str, output: str, value: str, fake: bool) -> None:
    """Set an output, and show what the board then reads back. It stays so when the command ends."""
    with _exit_codes(ctx), _open(ctx, target, fake) as drv:
        found = drv.set(output, value)
        spec = drv.profile.outputs[output]
        told = "" if spec.readback else " (told; it cannot report itself)"
        _emit(ctx, {"instrument": target, "output": output, "value": found, "unit": spec.unit},
              f"{target} {output}: {_with_unit(found, spec.unit)}{told}")


@io.command()
@click.argument("target")
@click.argument("action")
@click.argument("params", nargs=-1, metavar="[NAME=VALUE]...")
@_fake
@click.pass_context
def run(ctx: click.Context, target: str, action: str, params: tuple[str, ...], fake: bool) -> None:
    """Carry out an action of the board, such as `move steps=200`. It is never repeated by itself."""
    with _exit_codes(ctx), _open(ctx, target, fake) as drv:
        answer = drv.run(action, **_pairs(params))
        _emit(ctx, {"instrument": target, "action": action, "answer": answer},
              f"{target} {action}: {', '.join(f'{k}={v}' for k, v in answer.items()) or 'done'}")


# ---- Safe State -------------------------------------------------------------------------------------------------
def _safe_line(target: str, profile: IoProfile, r: SafeStateResult) -> str:
    out = profile.outputs.get(r.channel)
    value = "safe" if out is None else _with_unit(out.safe, out.unit)
    return f"{target} {r.channel}: " + {
        "confirmed": f"{value} (confirmed)",
        "unconfirmed": f"{value} was sent; it cannot report itself: look at it",
    }.get(r.outcome, f"NOT SAFE: {r.detail}")


@io.command()
@click.argument("target")
@_fake
@click.pass_context
def safe(ctx: click.Context, target: str, fake: bool) -> None:
    """Safe State: every output to its safe value now, whoever controls the board.

    Nothing is changed again until `io rearm`. Exit code 2 if an output may not be safe, also because it cannot report
    itself. This board only: supplies and loads have their own (`psu safe`, `load safe`)."""
    with _exit_codes(ctx), _open_to_look(ctx, target, fake) as drv:
        failed: SafeStateError | None = None
        try:
            results = drv.safe_state()
        except SafeStateError as exc:
            results, failed = exc.results, exc
        record_error = drv.last_stop.record_error if drv.last_stop is not None else ""
        to_confirm = [r.channel for r in results if r.outcome == "unconfirmed"]
        _emit(ctx, {"instrument": target, "safe": failed is None and not to_confirm, "to_confirm": to_confirm,
                    "record_error": record_error or None,
                    "outputs": {r.channel: {"outcome": r.outcome, "detail": r.detail} for r in results}},
              "\n".join(_safe_line(target, drv.profile, r) for r in results) or f"{target}: it has no outputs")
        click.echo(f"{target} is locked until `metrideck io rearm {target}`.", err=True)
        if record_error:
            click.echo(f"{target}: the Safe State could not be put on record ({record_error}): a restarted service would "
                       "not know of it.", err=True)
        if failed is not None:
            raise failed
        if to_confirm:
            raise DsoError(f"{target}: {', '.join(to_confirm)} cannot report itself, so it may not be safe: look at it")


@io.command()
@click.argument("target")
@_fake
@click.pass_context
def rearm(ctx: click.Context, target: str, fake: bool) -> None:
    """Let the board be used again after a Safe State. It switches nothing on."""
    with _exit_codes(ctx), _open_to_look(ctx, target, fake) as drv:
        drv.rearm()
        _emit(ctx, {"instrument": target, "rearmed": True}, f"{target}: enabled again")


@click.command(name="safe")
@click.pass_context
def bench_safe(ctx: click.Context) -> None:
    """Safe State for the whole bench: every supply and load off, every I/O board at its safe values, whoever controls
    them.

    Fans and the like go at once, relays when the supplies and loads are off, 2 s later at most. Nothing is changed again
    until you enable each instrument. Exit code 2 if something may still be on, also because it cannot report itself."""
    with _exit_codes(ctx):
        if name := ctx.obj["instrument_name"]:
            raise ValueError("this is for the whole bench. For one instrument: " + " or ".join(
                f"metrideck {group} safe {name}" for group in ("psu", "load", "io")))
        if _is_fake(ctx, False):
            raise ValueError("a simulated instrument exists only in the program that opened it: there is none to switch off")
        stop = ask_the_service("metrideck safe")
        go_on = {ident: f"metrideck {group} rearm {ident}" for ident, group in stop.locked.items()}
        doubtful = {how: [f"{r.instrument} {r.channel}" for r in stop.results if r.outcome == how]
                    for how in ("failed", "unconfirmed")}
        _emit(ctx, {"safe": not any(doubtful.values()), "results": to_wire(stop.results), "locked": go_on,
                    "record_errors": stop.record_errors},
              "\n".join(_bench_line(r, stop.locked.get(r.instrument, "")) for r in stop.results)
              or "There is no supply, load or I/O board: nothing was switched.")
        for ident, error in stop.record_errors.items():
            click.echo(f"{ident}: the Safe State could not be put on record ({error}): a restarted service would not know "
                       "of it.", err=True)
        for r in stop.results:
            if r.outcome == "unconfirmed" and stop.locked.get(r.instrument) == "psu":
                click.echo(f"Once you have looked at it: metrideck psu confirm-off {r.instrument} --ch {r.channel}", err=True)
        if go_on:
            click.echo("Locked until you enable it again: " + ", ".join(go_on.values()), err=True)
        if doubtful["failed"]:
            raise DsoError(f"{', '.join(doubtful['failed'])} may still be on, or not at the safe value")
        if doubtful["unconfirmed"]:
            raise DsoError(f"{', '.join(doubtful['unconfirmed'])} cannot report itself, so it may still be on: look at it")


def _bench_line(r: BenchResult, group: str) -> str:
    power = group in ("psu", "load")
    return f"{r.instrument} {r.channel}: " + {
        "confirmed": "OFF (confirmed)" if power else f"safe ({r.detail})",
        "unconfirmed": ("OFF" if power else "the safe value") + " was sent; it cannot report itself: look at it",
    }.get(r.outcome, f"{'may still be ON' if power else 'NOT SAFE'}: {r.detail}")


# ---- writing the file, testing the board ------------------------------------------------------------------------
def _refuse_if_the_service_has_it(profile: IoProfile, endpoint: str) -> None:
    """Two programs on one board would take each other's answers."""
    def same_place(text: object) -> str:
        with_all = normal_endpoint(str(text), connection="tcp" if profile.connection.endswith("tcp") else "serial",
                                   default_port=profile.settings.default_port) or ""
        return os.path.realpath(with_all) if with_all.startswith("/") else with_all.casefold()

    def is_here(port: object) -> bool:
        try:
            return same_place(port) == here
        except ValueError:                      # a port of another kind, such as /dev/ttyACM0 for a board on the network
            return False

    here = same_place(endpoint)
    service = launch.find_service()
    status = None if service is None else launch.fetch_status(service, protocol=2)
    for name, entry in ((status or {}).get("instruments") or {}).items():
        if entry.get("port") and entry.get("state") != "closed" and is_here(entry["port"]):
            raise DsoError(f"{endpoint} is in use: the MetriDeck service has a connection to it open, as {name!r}. "
                           f"`metrideck io status {name}` shows it; the service lets go of it when it stops "
                           "(metrideck service --stop)")


@io.command(name="try")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("endpoint", metavar="PORT_OR_ADDRESS", required=False)
@_fake
@click.pass_context
def try_(ctx: click.Context, file: Path, endpoint: str | None, fake: bool) -> None:
    """Try a description file while you are writing it: ask the board, show every line and what it was taken for.

    It switches nothing and needs no `instruments add`. `>` was sent, `<` was understood, `?` fits nothing in the file."""
    with _exit_codes(ctx):
        profile = load_io_profile(file)
        lines: list[tuple[str, str]] = []

        def show(way: str, line: str) -> None:
            lines.append((way, line))
            if not _as_json(ctx):
                click.echo(f"{way} {line}")

        if _is_fake(ctx, fake):
            clock = VirtualClock()
            link = open_link(profile, SimBoard(profile, clock=clock).connect, clock=clock, sleep=clock.sleep)
        else:
            if not endpoint:
                raise ValueError("where is the board? Give its port or address, such as COM7 or 192.168.1.60:5020 "
                                 "(or --fake for a simulated one)")
            _refuse_if_the_service_has_it(profile, endpoint)
            clock, link = time.monotonic, open_link(profile, lambda: open_stream(profile, endpoint))
        link.trace = show
        found, failures = _ask_for_everything(link, profile, clock)
        channels = {**profile.outputs, **profile.inputs}
        understood = "    ".join(f"{name} = {found[name] if name in found else 'nothing heard'}" for name in channels)
        if _as_json(ctx):
            click.echo(json.dumps({"lines": lines, "readings": {k: to_wire(r) for k, r in found.items()},
                                   "errors": failures}))
        else:
            click.echo(f"  {understood}")
        if failures:
            raise DsoError("; ".join(failures))


def _ask_for_everything(link: BoardLink, profile: IoProfile,
                        clock: Callable[[], float]) -> tuple[dict[str, Reading], list[str]]:
    """Each question of the file once, and what the board prints by itself, for as long as that may take."""
    found: dict[str, Reading] = {}
    failures: list[str] = []
    refused: dict[str, str] = {}                # what became of a channel that was read together with others

    def missed(exc: ExchangeFailed) -> None:
        refused[exc.wanted] = f"{exc.sent}: {exc.why}"
    link.missed = missed
    try:
        link.open()
        index = 0                               # (two modules that can only be written to have the same, empty, names)
        while index < len(link.polls):
            names, before, module = link.polls[index], len(link.polls), link.module_of(index)
            try:
                found.update(link.poll(index))
            except ExchangeFailed as exc:
                failures.append(f"{f'device id {module.device}: ' * module.one_of_several}{exc.sent}: {exc.why}")
                if exc.kind == "lost":
                    return found, failures
            else:
                failures += [refused[f"read {name}"] for name in names if name not in found and f"read {name}" in refused]
            index += 1 + len(link.polls) - before       # (it may have been split, and all its parts were read)
        until = clock() + profile.settings.stale_s
        while (missing := [n for n in link.printed if n not in found]) and (left := until - clock()) > 0:
            found.update(link.listen(left))
        if missing:
            failures.append(f"the board printed nothing about {', '.join(missing)} within {profile.settings.stale_s:g} s")
    finally:
        link.close()
    return found, failures


@io.command()
@click.argument("target")
@click.argument("outputs", nargs=-1, metavar="[OUTPUT=VALUE]...")
@_fake
@click.pass_context
def check(ctx: click.Context, target: str, outputs: tuple[str, ...], fake: bool) -> None:
    """Test a finished board: set the outputs you name, read them back, and see whether it goes safe by itself.

    IT SWITCHES: name only outputs that may be switched now. Everything is made safe at the end."""
    with _exit_codes(ctx), _open(ctx, target, fake) as drv:
        profile = drv.profile
        wanted = {}
        for name, value in _pairs(outputs).items():
            if name not in profile.outputs:
                profile.channel(name)               # says what there is, if it is nothing at all
                raise ValueError(f"{name} is an input: it can only be read")
            wanted[name] = profile.outputs[name].wanted(value)

        def say(text: str) -> None:
            if not _as_json(ctx):
                click.echo(text)

        view = drv.status()
        say("\n".join(_status_lines(target, profile, drv.where, view)))
        read_back = {}
        for name, value in wanted.items():
            spec = profile.outputs[name]
            read_back[name] = drv.set(name, value)
            reads = f"reads {_with_unit(read_back[name], spec.unit)}" if spec.readback else \
                "it cannot report itself: look at it"
            say(f"{name}: set to {_with_unit(value, spec.unit)}, {reads}")
        timer, problems = _look_for_its_timer(drv, view, say)
        to_confirm = [r.channel for r in drv.all_safe() if r.outcome == "unconfirmed"]
        say(f"{', '.join(to_confirm)} was told its safe value and cannot report itself: look at it" if to_confirm
            else "everything is at its safe value again")
        if _as_json(ctx):
            click.echo(json.dumps({"instrument": target, "read_back": read_back, "goes_safe_by_itself": timer,
                                   "to_confirm": to_confirm, "problems": problems}))
        if problems:
            raise DsoError("; ".join(problems))


def _look_for_its_timer(drv: IoDriver, view: IoView, say: Callable[[str], None]) -> tuple[bool | None, list[str]]:
    """Say nothing to the board for longer than its file allows, and see what its outputs then do. None: not seen."""
    outs = {name: out for name, out in drv.profile.outputs.items() if out.readback}
    before = {o.channel: o.value for o in drv.status(refresh=False).outputs}
    away = [name for name, out in outs.items() if before[name] is not None and not out.same(before[name], out.safe)]
    if not view.goes_safe_by_itself:
        say("no `keepalive` in its file: what is on stays on if this PC fails")
        return None, []
    if not away:
        say("whether it goes safe by itself was not looked at: name an output that can be read back, with a value that is "
            "not its safe one")
        return None, []
    seconds = 1.5 * view.timeout_s + 1
    say(f"no word to the board for {seconds:g} s ...")
    after, problems = drv.check_timer(seconds), []
    for name, out in outs.items():
        now, safe_value = after[name], _with_unit(out.safe, out.unit)
        if now.value is None:
            problems.append(f"{name}: no value after the silence ({now})")
        elif out.same(now.value, out.safe):
            continue
        elif name in away and out.same(now.value, before[name]):
            problems.append(f"{name} did NOT go safe by itself: after {seconds:g} s without contact it still reads "
                            f"{_with_unit(now.value, out.unit)}")
        else:
            problems.append(f"{name}: the board set it to {_with_unit(now.value, out.unit)}, the file says {safe_value}")
    if not problems:
        say(f"went safe by itself: {', '.join(away)}, within {seconds:g} s without contact (by its file: after "
            f"{view.timeout_s:g} s)")
    return not problems, problems
