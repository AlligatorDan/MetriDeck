"""`metrideck mask`: a saved capture against one of a known good board."""
from __future__ import annotations

import json
from pathlib import Path

import click

from .cli_fluke import _exit_codes
from .units import format_eng, parse_eng


def _number(ctx: click.Context, param: click.Parameter, value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return parse_eng(value)
    except ValueError as e:
        raise click.BadParameter(str(e), ctx, param) from e


def _channel(ctx: click.Context, param: click.Parameter, value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip().lower().removeprefix("ch")
    letters = {"a": 1, "b": 2, "c": 3, "d": 4}                  # the inputs of a Fluke
    number = letters.get(text) or (int(text) if text.isdecimal() else 0)
    if number < 1:
        raise click.BadParameter(f"a channel is ch1, 1 or A, not {value!r}", ctx, param)
    return number


@click.command()
@click.argument("capture")
@click.option("--reference", required=True, help="The good capture: a file, or the name of a capture in the Library.")
@click.option("--tol-v", required=True, callback=_number, help="How far up and down it may be off, like 100m.")
@click.option("--tol-t", default=None, callback=_number, help="How far left and right, like 2u (default: one sample).")
@click.option("--ch", "channel", default=None, callback=_channel, help="The channel (needed if the capture has several).")
@click.option("--reference-ch", default=None, callback=_channel, help="That of the reference, if it is another one.")
@click.option("--from", "start", default=None, callback=_number, help="Judge from here on, in seconds from the trigger, like -10u.")
@click.option("--to", "stop", default=None, callback=_number, help="Judge up to here.")
@click.option("--svg", "svg_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write a picture of the mask and the waveform.")
@click.option("--captures-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Override the Library captures folder.")
@click.pass_context
def mask(ctx: click.Context, capture, reference, tol_v, tol_t, channel, reference_ch, start, stop, svg_path, captures_dir):
    """Does CAPTURE look like the one of a good board?

    Both are laid over each other at the trigger. CAPTURE passes if it stays within the tolerances around the reference.
    Exit code 0: it does, 1: it does not, 2: the two cannot be compared.

    \b
    metrideck mask board7.npz --reference golden.npz --ch 1 --tol-v 100m --tol-t 2u
    """
    with _exit_codes(ctx):
        from .mask import compare, load_reference

        new, good = _records((capture, reference), captures_dir)
        data = new.load_capture()
        if channel is None:
            if len(data.traces) != 1:
                raise ValueError(f"{new.npz.name} has the channels {', '.join(map(str, sorted(data.traces)))}: say which with --ch")
            channel = next(iter(data.traces))
        if channel not in data.traces:
            raise ValueError(f"{new.npz.name} has no channel {channel} (it has: {', '.join(map(str, sorted(data.traces)))})")
        against = load_reference(good.load_capture(), reference_ch or channel)
        result = compare(data.traces[channel], against, tol_v=tol_v, tol_t=tol_t, start=start, stop=stop)
        if svg_path is not None:
            svg_path.write_text(result.svg(f"{new.name}, CH{channel}"), encoding="utf-8")
        if data.fresh is False:
            click.echo(f"warning: {new.npz.name} was taken from a stopped scope, so it may be older than it looks", err=True)
        if ctx.obj["json"]:
            click.echo(json.dumps({
                "capture": str(new.npz), "reference": str(good.npz), "channel": channel, "passed": result.passed,
                "margin": result.margin, "unit": result.unit, "reason": result.reason, "tol_v": result.tol_v, "tol_t": result.tol_t,
                "start": result.start, "stop": result.stop, "samples": result.samples, "samples_outside": result.samples_outside,
                "parts_outside": result.parts_outside,
                "outside": [{"start": p.start, "stop": p.stop, "by": p.by if p.by == p.by else None, "at": p.at} for p in result.outside],
                "svg": str(svg_path) if svg_path else None}, indent=2, allow_nan=False))
        else:
            judged = f"{format_eng(result.start, 's')} to {format_eng(result.stop, 's')}, {result.samples} samples"
            said = f"margin {format_eng(result.margin, result.unit)}" if result.passed else result.reason
            click.echo(f"{'PASS' if result.passed else 'FAIL'}  CH{channel}: {said}\n  judged: {judged}, within "
                       f"{format_eng(result.tol_v, result.unit)} and {format_eng(result.tol_t, 's')} of {good.npz.name}"
                       + (f"\n  picture: {svg_path}" if svg_path else ""))
        if not result.passed:
            ctx.exit(1)


def _records(names: tuple[str, ...], captures_dir: Path | None) -> list:
    """The captures that are meant. Files need no look through the Library, which can be long."""
    from .config import DeskConfig
    from .records.find import find_record
    from .records.library import CaptureRecord, Library

    saved = [] if all(Path(name).is_file() for name in names) else \
        Library(captures_dir or DeskConfig.load().captures_dir).list_captures()
    found = [find_record(name, saved) for name in names]
    for name, record in zip(names, found):
        if not isinstance(record, CaptureRecord):
            raise ValueError(f"{name} is not a capture")
    return found
