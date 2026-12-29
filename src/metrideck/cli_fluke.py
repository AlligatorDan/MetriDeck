"""A Fluke ScopeMeter on the command line: `metrideck fluke ...`, and the Fluke versions of `capture`,
`measure` and `watch` that `metrideck -i NAME` runs.

A configured meter is reached through the MetriDeck service, which lets several programs take turns. With
`--direct` (or a `--port` no configured meter is on) the serial port is opened by this program.

Exit codes as for the rest of `metrideck`: 0 ok, 2 error (meter, port, file or arguments), 130
interrupted. The meter is closed, back at 1200 baud, before any error is reported.
"""
from __future__ import annotations

import contextlib
import csv
import errno
import functools
import inspect
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import timedelta
from itertools import zip_longest
from pathlib import Path

import click
import numpy as np
from click.shell_completion import CompletionItem

from .datalog.trend import save_trend_log, split_channel_names
from .errors import DsoError, FlukeRejected, ProtocolError, RecordingWouldStop
from .instruments.fluke import Fluke123, TrendRecord
from .instruments.fluke.f123 import READING_FIELDS
from .instruments.fluke.link import SerialLink
from .instruments.fluke.profiles import PROFILE_123, PROFILES, FlukeProfile
from .instruments.fluke.remote import refuse_port_held_by_service
from .instruments.fluke.scopemeter import HELD_MESSAGE, FlukeScopeMeter, writable_names
from .instruments.fluke.setup_map_190 import DMM_CURRENT_PROBES_190, DMM_FUNCTIONS_190
from .instruments.models import MODELS
from .instruments.registry import InstrumentConfig, load_instruments, normalize_port
from .units import format_eng
from .waveform import Capture

log = logging.getLogger(__name__)

_MODEL = "fluke123"                             # the registry's model id
_NO_FLUKE = "no Fluke configured: metrideck instruments add fluke123 COMx"
# ... and the same situation as a log sees it (L12). The plain download's advice offers `--port`, and a log
# refuses exactly that a moment later: its meter has to be one the service reaches, which means one in the
# instrument list. Someone following the offered route would be refused by the command they were typing, so
# the log is told what actually works - register the meter - and where the port route does still belong.
_NO_FLUKE_LOG = (f"{_NO_FLUKE}. A log is written through the MetriDeck service, which reaches the meters in the "
                 f"instrument list: register the meter, then leave --port out. A plain `trend download A --csv` "
                 f"is the command that opens --port itself. --fake uses a simulated meter instead.")
_SWITCH_ON_IS_DIRECT = "switching on needs --direct --port COMx (the service cannot reach a meter that is off)"
_ITEMS = tuple(dict.fromkeys(name.split(".")[1] for name in READING_FIELDS))
# Which letter a CHANNEL argument spells and which input a capture channel number is both follow the
# meter's model: its letters are `MODELS[model].channels` - A and B for a 123, A to D for a four-channel
# 190 Series II (ruling R5). A number or `ch<number` spells the letter in that position: a 190's front
# panel says C where its channel number says 3.
_FLUKE123_LETTERS = ("A", "B")              # every Fluke the instrument list can hold, and `--fake`
# Which QW refusal can mean "this input is off", and whether that fallback is allowed at all, comes from the
# meter's profile: see `_off_input` and `_off_waveforms`.
_NOT_AVAILABLE = 2                              # the acknowledge for what the meter's present state has not
_PORT_ENV = "METRIDECK_FLUKE_PORT"
_FAKE_MODE_ENV = "METRIDECK_FLUKE_FAKE_MODE"
_FAKE_MODES = ("scope", "trend", "roll")
_TREND_STATISTICS = tuple(name for name in READING_FIELDS if not name.endswith((".main", ".sub")))
_CLEAR_MEMORY_WARNING = ("clear-memory erases all of the meter's memories (what is stored on the meter, such "
                         "as saved setups). This cannot be undone. Nothing was sent; add --yes to go ahead.")


def _named_fluke_model(ctx: click.Context | None):
    """The `ModelDescription` of the ScopeMeter `-i` named, or None for "whatever meter this ends up
    reaching". `-i` is resolved by the root callback, before a `fluke` command's arguments are parsed, which
    is the only moment those arguments can know which meter they are for: Click's choices are fixed at import
    time, and a Fluke 190 is in no instrument list to look in - it is reached only by `-i` naming it, so a
    `-i` that named one is the only way the arguments can tell. With no `-i`, or an `-i` that names no
    ScopeMeter, the letters are the 123's, exactly as they always were."""
    if ctx is None or not getattr(ctx, "obj", None) or ctx.obj.get("instrument_name") is None:
        return None
    selected = ctx.obj.get("instrument")
    if selected is None or selected.model not in PROFILES:
        return None
    return MODELS.get(selected.model)


def _meter_letters(ctx: click.Context | None) -> tuple[str, ...]:
    """The input letters of the meter the arguments are for: the model `-i` names has, or a 123's."""
    model = _named_fluke_model(ctx)
    return model.channels if model is not None else _FLUKE123_LETTERS


def _named_fluke_profile(ctx: click.Context | None) -> FlukeProfile:
    """The profile of the ScopeMeter this command line names, decided the same way and at the same moment as
    `_named_fluke_model`: `-i` naming a meter the instrument list or the running service reports is the only
    way the arguments can know which meter they are for, and it is decided without opening or looking for
    anything. Every other command line - `--fake` (always this program's simulated 123), a plain `--port`, or
    nothing - is the Fluke 123 this group has always driven, and keeps its numbers."""
    if ctx is None or not getattr(ctx, "obj", None):
        return PROFILE_123
    selected = ctx.obj.get("instrument")
    if ctx.obj.get("instrument_name") is not None and selected is not None:
        return PROFILES.get(selected.model, PROFILE_123)
    return PROFILE_123


def _refuse_fake_of_other_model(ctx: click.Context) -> None:
    """`--fake` is this program's own simulated Fluke 123. Beside a `-i` that names a different ScopeMeter
    it would open the wrong meter - a 123 behind arguments checked against the model `-i` named, with a
    123's inputs and none of a 190's reading slots - so it is refused before anything opens, as the log
    command already refuses it for a 190 reading: the service's simulated 190 is reached by leaving it out.
    Without `--fake` there is nothing to refuse."""
    if not (ctx.obj["fake"] or ctx.obj.get("fluke_fake")):
        return
    model = _named_fluke_model(ctx)
    if model is None or model.id == _MODEL:
        return
    raise click.UsageError(
        f"--fake is this program's own simulated Fluke 123, not the {model.display_name} that "
        f"-i {ctx.obj['instrument_name']} names: leave --fake out to use the simulated "
        f"{model.display_name} the MetriDeck service reports", ctx)


def _slot_readings_refusal(ctx: click.Context) -> None:
    """T3b-c: on a meter whose readings are the display slots of its own screen - a 190 Series II's R1 to
    R4, whichever input each slot happens to read - `measure` and `watch` have nothing to map: a channel
    and an item cannot name a slot. Refused on the arguments, before a meter is opened, and the refusal
    says where slots are read: `fluke readings` for one look, `log --read ID:R1` for a recording. A 123
    names its readings by input and item, and its measure and watch are unchanged."""
    model = _named_fluke_model(ctx)
    if model is None or model.id == _MODEL:
        return
    slots = tuple(PROFILES[model.id].reading_fields)
    if any("." in name for name in slots):
        return                                              # readings named by input and item: allowed
    named = ctx.obj["instrument"].id
    joined = f"{', '.join(slots[:-1])} and {slots[-1]}" if len(slots) > 2 else " and ".join(slots)
    raise click.UsageError(
        f"a {model.display_name}'s readings are its display slots {joined}, which no channel and item "
        f"can name: for one look, metrideck -i {named} fluke readings; for readings repeated into a "
        f"log, metrideck log --read {named}:R1 ...", ctx)


def _check_input_letters(ctx: click.Context, param: click.Parameter, value: str | None,
                         *, single: bool) -> str | None:
    """A capture's INPUTS or a trend download's CHANNEL, checked against the meter before the meter is
    opened or anything is sent: one of its input letters (`single`), or several of them joined in its own
    order. For every meter the instrument list can hold - and for `--fake`, and for a plain `--port` - that
    is the 123's A, B and AB, refused in Click's own words exactly as they always were. A Fluke 190 Series
    II refuses two ways: a letter its model has no input for names the inputs it does have, and a real
    letter spelled wrongly - twice, or out of order - says inputs are given once each, in the meter's
    order."""
    if value is None:
        return None
    model = _named_fluke_model(ctx)
    if model is None or model.id == _MODEL:
        choices = _FLUKE123_LETTERS if single else ("A", "B", "AB")
        return click.Choice(choices, case_sensitive=False).convert(value, param, ctx)
    letters = model.channels
    combo = value.upper()
    if single:
        if combo in letters:
            return combo
        why = _no_input_words(value, model, together=False)
    elif combo and not set(combo) - set(letters):
        in_order = combo == "".join(letter for letter in letters if letter in combo)
        once_each = len(set(combo)) == len(combo)
        if combo and in_order and once_each:
            return combo
        examples = [letters[0], letters[0] + letters[-1], "".join(letters)]
        why = (f"{value!r} is not how the {model.display_name}'s inputs are given: each of "
               f"{', '.join(letters)} once, in the meter's order - for example "
               f"{', '.join(dict.fromkeys(examples))}")
    else:
        why = _no_input_words(value, model)
    hint = f"[{'|'.join(letters if single else (*letters, ''.join(letters)))}]"
    raise click.BadParameter(why, ctx=ctx, param=param, param_hint=f"'{hint}'")


def _no_input_words(value: str, model, *, together: bool = True) -> str:
    """The refusal of a letter this model has no input for, naming the inputs it does have."""
    words = f"{value!r} names no input of {model.display_name}: its inputs are {', '.join(model.channels)}"
    return words + (f", captured together as {''.join(model.channels)}" if together else "")


class _InputLetters(click.ParamType):
    """The type of a capture's INPUTS and a trend download's CHANNEL and `--log`. It checks nothing itself
    - the argument callbacks below check the letters against the meter's model - but it completes like
    the `click.Choice`s these arguments carried before: the 123's A, B and AB, filtered by prefix as a
    Choice filters, which is what a 123's shell user has always been offered."""
    name = "text"

    def __init__(self, candidates: tuple[str, ...]):
        self.candidates = candidates

    def convert(self, value, param, ctx):
        return value

    def shell_complete(self, ctx, param, incomplete):
        return [CompletionItem(c) for c in self.candidates if c.upper().startswith(incomplete.upper())]


def _capture_inputs_argument(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    return _check_input_letters(ctx, param, value, single=False)


def _check_trend_names(ctx: click.Context, param: click.Parameter, value: str | None, *,
                       single: bool) -> str | None:
    """A trend download's CHANNEL or `--log`. A 123's and a 190's are checked as they always were (their inputs,
    `_check_input_letters`). A 199C's are its readings: `split_channel_names` reads `R1`, `R2`, `R1R2` in the
    meter's order, and a channel argument takes exactly one. The value handed on is the channels spelt as the
    meter spells them, `R1R2` for `r1,r2`."""
    if value is None:
        return None
    if _by_input(ctx):
        return _check_input_letters(ctx, param, value, single=single)
    names = _trend_names(ctx)
    display = _named_fluke_model(ctx).display_name
    try:
        chosen = split_channel_names(value, names)
    except ValueError:
        chosen = ()
    if not chosen or (single and len(chosen) != 1):
        if single:
            why = f"{value!r} names no channel of {display}: give {' or '.join(names)}"
        else:
            why = (f"{value!r} names no channel of {display}: its TrendPlot channels are {' and '.join(names)}, "
                   f"each given once in the meter's order (for example {', '.join((*names, ''.join(names)))})")
        hint = _trend_metavar(ctx, single=single, static="")
        raise click.BadParameter(why, ctx=ctx, param=param, param_hint=f"'{hint}'")
    return "".join(chosen)


def _trend_channel_argument(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    return _check_trend_names(ctx, param, value, single=True)


def _trend_log_argument(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    return _check_trend_names(ctx, param, value, single=False)


def _trend_names(ctx: click.Context | None) -> tuple[str, ...]:
    """The channels of a TrendPlot download of the meter these arguments are for: its inputs for a 123 or a 190
    (`trend_trace` is keyed by them), and a 199C's readings R1 and R2 (ruling P8: `trend_trace`'s own keys)."""
    return tuple(_named_fluke_profile(ctx).trend_trace)


def _by_input(ctx: click.Context | None) -> bool:
    """True when the meter's TrendPlot records are by input - a 123's and a 190's, checked as they always were -
    and False for a meter whose records are by reading (a 199C's R1 and R2)."""
    profile = _named_fluke_profile(ctx)
    return set(profile.trend_trace) <= set(profile.inputs)


def _trend_metavar(ctx: click.Context | None, *, single: bool, static: str) -> str:
    """The metavar of a trend download's channel (`single`) or `--log`: the 123's and the 190's are `static`, as
    they always were; a 199C's name its readings, `[R1|R2]` and `R1|R2|R1R2`."""
    if _by_input(ctx):
        return static
    names = _trend_names(ctx)
    return f"[{'|'.join(names)}]" if single else "|".join((*names, "".join(names)))


class _TrendChannelArgument(click.Argument):
    """`trend download`'s CHANNEL: its metavar is the channels of the meter `-i` names (see `_trend_metavar`)."""

    def make_metavar(self, ctx=None):
        return _trend_metavar(ctx, single=True, static=self.metavar) if self.metavar else \
            super().make_metavar(ctx)


class _TrendLogOption(click.Option):
    """`trend download --log`: its metavar is the channels of the meter `-i` names (see `_trend_metavar`), and
    its help says what they are (`_TREND_LOG_199C_HELP` for a 199C; a 123's and a 190's is what it always was)."""

    def make_metavar(self, ctx=None):
        return _trend_metavar(ctx, single=False, static=self.metavar) if self.metavar else \
            super().make_metavar(ctx)

    def get_help_record(self, ctx):
        record = super().get_help_record(ctx)
        if record is None or _by_input(ctx):
            return record
        return record[0], _TREND_LOG_199C_HELP


_TREND_199C_HELP = ("Download the TrendPlot record of reading R1 or R2 (--log R1R2 takes both, as one log). "
                    "A Fluke 199C's TrendPlot is by reading, not by input.")
_TREND_LOG_199C_HELP = ("Save the recording as a log (a CSV, its JSON sidecar and its journal): one row per sample "
                        "time, both readings side by side, each with its own min and max.")


class _TrendDownloadCommand(click.Command):
    """`trend download`: its description is the 123's and 190's, unless `-i` names a 199C, whose channels are its
    readings R1 and R2 (`_TREND_199C_HELP`), so every example the help gives is one the meter takes."""

    def format_help_text(self, ctx, formatter):
        if _by_input(ctx):
            return super().format_help_text(ctx, formatter)
        formatter.write_paragraph()
        with formatter.indentation():
            formatter.write_text(_TREND_199C_HELP)


class _StopRecordingOption(click.Option):
    """`trend download --stop-recording`, a 199C's word: its help line is shown for a meter whose channels are
    readings only, so a 123's or a 190's help is exactly what it was. The flag is accepted for any meter."""

    def get_help_record(self, ctx):
        return None if _by_input(ctx) else super().get_help_record(ctx)


def _input_letter(meter: Fluke123, channel: int) -> str:
    """The meter's own name for a capture channel: the profile's inputs, in order, are channels 1, 2, ..."""
    return meter.profile.inputs[channel - 1]


def _note_held(meter: Fluke123) -> None:
    """One line to stderr while the meter's display is held (frozen): every value the command reads from it
    may be one it froze rather than one it is measuring now. Said once per command, whatever else the command
    prints, and it changes no output and no exit code. The read is advisory: a meter whose status word is
    refused or garbled (`ProtocolError`) says nothing about HOLD and the command carries on to what it was
    asked, whose own error handling is unchanged. A lost or timed-out connection, or a hold taken over, is not
    advisory - it ends the command with its own error, as the command's next request would anyway. A model
    with no acquisition HOLD (`has_hold`) is never asked, so a Fluke 123 sends and prints exactly what it
    always did."""
    try:
        held = meter.profile.has_hold and meter.status().display_held
    except ProtocolError:
        return
    if held:
        click.echo(HELD_MESSAGE, err=True)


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


def _fake_mode() -> str:
    mode = os.environ.get(_FAKE_MODE_ENV) or "scope"
    if mode not in _FAKE_MODES:
        raise ValueError(f"{_FAKE_MODE_ENV} must be one of {', '.join(_FAKE_MODES)}, not {mode!r}")
    return mode


def _command_name(ctx: click.Context) -> str:
    """How other programs see this one while it holds or waits for the meter: `metrideck fluke screen`."""
    names = []
    while ctx.parent is not None:
        names.append(ctx.info_name)
        ctx = ctx.parent
    return " ".join(["metrideck", *reversed(names)])


def _connect(ctx: click.Context, config: InstrumentConfig, *, share: bool = False) -> Fluke123:
    """The configured meter `config` through the service, queueing for it if another program has it. The
    service refuses if it has that id on another port than `config` says (it has not reloaded the registry): a
    command meant for one meter never reaches another. `share` is for a program that wants the meter one
    command at a time (a log), rather than for the length of its own session."""
    instrument = config.id
    noticed = []

    def on_wait(holder):
        if noticed:
            return
        noticed.append(True)
        click.echo(f"waiting for {holder.get('name', '?')} (PID {holder.get('pid', '?')}) to finish with the "
                   f"meter ({instrument})…" if holder else f"waiting for the meter ({instrument})…", err=True)

    return Fluke123.connect(instrument, name=_command_name(ctx), wait_s=ctx.obj["wait_scope"], on_wait=on_wait,
                            expect_port=config.port, share=share)


def _open_instrument(ctx: click.Context, config: InstrumentConfig) -> Fluke123:
    """The meter `-i` named, honouring the global --fake and --direct. `--direct` opens it the way `fluke --direct`
    does (`_open`): on the registry's port, with the profile the model has."""
    _refuse_fake_of_other_model(ctx)
    if ctx.obj["fake"]:
        return Fluke123.connect(fake=True, fake_mode=_fake_mode())
    if ctx.obj["direct"]:
        entry = _registry_entry(ctx)
        return _direct_meter_for(PROFILES.get(config.model, PROFILE_123), entry,
                                 config.port if entry is None else entry.port)
    return _connect(ctx, config)


def _registry_entry(ctx: click.Context) -> InstrumentConfig | None:
    """The instrument registry file's own entry for the meter `-i` names, or None. Only a model the registry can
    hold (`addable`) and not the 123 (whose `-i` port has always been used, wherever `-i` found it) has one; the
    entry must have the same id and the same model. `--direct` takes its port, and the profile it opens with, from
    this entry and never from the port the running service reported, which a concurrent registry change can
    disagree with."""
    if ctx.obj["instrument_name"] is None:
        return None
    selected = ctx.obj["instrument"]
    model = MODELS.get(selected.model)
    if selected.model == _MODEL or model is None or not model.addable:
        return None
    return next((config for config in load_instruments()
                 if config.id == selected.id and config.model == selected.model), None)


def _direct_port(ctx: click.Context, entry: InstrumentConfig | None = None) -> str:
    """The serial port `--direct` opens: `--port`; else, for a 123 `-i` names, its port; else, for a registered
    non-123 meter, the registry entry's port (`entry`, see `_registry_entry`). Otherwise the missing-port error."""
    port, selected = ctx.obj["fluke_port"], ctx.obj["instrument"]
    if not port and ctx.obj["instrument_name"] is not None:
        if selected.model == _MODEL:
            port = selected.port                            # --direct with -i: the named 123's port
        elif entry is not None:
            port = entry.port                               # --direct with -i: the registered meter's own port
    if not port:
        raise click.UsageError(f"no meter port: give --port (for example: metrideck fluke --direct --port COM6 "
                               f"id) or set {_PORT_ENV}. --fake uses a simulated meter instead.", ctx)
    return port


def _configured_meters() -> list[InstrumentConfig]:
    return [config for config in load_instruments() if config.model in PROFILES]


def _service_instrument(ctx: click.Context, *, for_log: bool = False) -> InstrumentConfig | None:
    """The configured meter the `fluke` group reaches through the service, or None if it is to open the serial
    port itself: with --direct, or with a port no configured meter is on.

    `for_log` is set by the caller that is opening the meter to write a log (L12). Only the advice differs:
    with nothing registered, the plain command is pointed at `--port`, which it does take, while a log would
    be sent to a route its own opener refuses a line later."""
    if ctx.obj["fluke_direct"]:
        return None
    port, selected = ctx.obj["fluke_port"], ctx.obj["instrument"]
    named = ctx.obj["instrument_name"] is not None          # -i was given
    if named and selected.model not in PROFILES:            # any ScopeMeter, not only the 123
        raise click.UsageError(f"-i must name a Fluke for the fluke commands, not {selected.id!r}", ctx)
    meters = _configured_meters()
    if port:
        wanted = normalize_port(port)
        if named:
            # `--port` beside `-i` is a cross-check of one instrument, and a service-reported instrument has
            # a port too - in the service's report rather than the instrument list, which is where `selected`
            # came from. Only the registry's 123s are searched when no `-i` was given, as they always were.
            if selected.port and normalize_port(selected.port) == wanted:
                return selected
            raise click.UsageError(f"-i {selected.id} is on {selected.port}, but --port says {port}: leave one "
                                   f"of them out, or add --direct to open {port} itself", ctx)
        return next((c for c in meters if c.port == wanted), None)
    if named:
        return selected
    if not meters:
        if for_log:
            raise click.UsageError(_NO_FLUKE_LOG, ctx)
        raise click.UsageError(f"{_NO_FLUKE} (or give --port, or set {_PORT_ENV}, to open a serial port "
                               "directly; --fake uses a simulated meter instead)", ctx)
    if len(meters) > 1:
        raise click.UsageError(f"several Fluke meters are configured ({', '.join(c.id for c in meters)}): choose "
                               "one with metrideck -i NAME fluke ...", ctx)
    return meters[0]


def _direct_meter(port: str, profile: FlukeProfile) -> FlukeScopeMeter:
    """A ScopeMeter of `profile` on serial port `port`, opened by this program: what `FlukeScopeMeter.open` does,
    for a model whose profile is not the 123's (`Fluke123.connect` is the 123's own class, bound to its profile)."""
    refuse_port_held_by_service(port)
    link = SerialLink(port, profile=profile)
    link.open()
    try:
        return FlukeScopeMeter(link)
    except BaseException:
        link.close()                    # never leave the port open (and the meter at its transfer speed)
        raise


def _direct_meter_for(profile: FlukeProfile, entry: InstrumentConfig | None, port: str | None) -> Fluke123:
    """The meter a `--direct` command opens on `port`, with the profile of the model it names: the 123's own connect
    for a 123, for a meter the registry does not hold, or for no `-i` at all (as it always was), and otherwise a
    ScopeMeter of `profile` (`_direct_meter`). Shared by `fluke --direct` and the top-level `--direct`."""
    if profile is PROFILE_123 or entry is None:
        return Fluke123.connect(direct=True, port=port)
    if not port:
        raise ValueError(f"a serial port is required to open a {profile.display_name} (for example COM6)")
    return _direct_meter(port, profile)


def _open(ctx: click.Context) -> Fluke123:
    """The meter of a `fluke` command. The id its backup folder is filed under is left on the context here,
    from the target this opener resolved - the service's instrument, the simulated meter, or the registry
    entry's port and the model's profile for a direct open - so nothing reads the registry a second time
    after the meter is open (review I7)."""
    _refuse_fake_of_other_model(ctx)
    if ctx.obj["fluke_fake"]:
        ctx.obj["fluke_backup_ident"] = _MODEL
        return Fluke123.open(ctx.obj["fluke_port"], fake=True, fake_mode=_fake_mode())
    instrument = _service_instrument(ctx)
    if instrument is not None:
        ctx.obj["fluke_backup_ident"] = instrument.id
        return _connect(ctx, instrument)
    profile = _named_fluke_profile(ctx)
    entry = _registry_entry(ctx)                            # read once: the port and the profile are its own
    port = _direct_port(ctx, entry)
    # Finding 9: the folder comes from the normalized port - `com6`, `COM6` and `\\.\COM6` are one meter
    # on one port and file under one folder - with any remaining path separator replaced, so the ident
    # stays one safe folder-name component.
    ident_port = normalize_port(port).replace("\\", "_").replace("/", "_")
    ctx.obj["fluke_backup_ident"] = f"{profile.model_id}-{ident_port}"
    return _direct_meter_for(profile, entry, port)


def _log_meter(ctx: click.Context) -> Fluke123:
    """The meter of a `fluke` command that writes a log (ruling L12): through the service, on a port the
    instrument list knows, and shared.

    Every log producer reaches its instrument through the service - the live log with `--direct` refused for
    it (L9) and the desk's with the USB fallback refused as well (L10) - because the service is what shares
    one meter between programs and what knows which port a meter's id belongs to. A port this command opened
    itself would be a meter the service cannot see anyone using, and the log's own files would say a meter
    was recorded while another program was reading it. `--fake` is untouched: a simulated meter has no port.

    Shared because the export wants the meter only for its download: it holds it for that one acquisition and
    gives it back before writing three files, which for a day of TrendPlot is longer than the download."""
    _refuse_fake_of_other_model(ctx)              # `--fake` alone is untouched; beside a 190 `-i` it is not
    if ctx.obj["fluke_fake"]:
        named = ctx.obj["instrument_name"] is not None       # -i says which meter this recording is filed under
        ctx.obj["fluke_log_instrument"] = ctx.obj["instrument"].id if named else _MODEL
        return Fluke123.open(ctx.obj["fluke_port"], fake=True, fake_mode=_fake_mode())
    if ctx.obj["fluke_direct"]:
        raise click.UsageError("a log is written through the MetriDeck service, which shares the meter with "
                               "every other program: leave out --direct. A plain `trend download A --csv` "
                               "still opens --port itself", ctx)
    instrument = _service_instrument(ctx, for_log=True)
    if instrument is None:
        raise click.UsageError(f"a log is written through the MetriDeck service, which reaches the meters in "
                               f"the instrument list, and {ctx.obj['fluke_port']} is not one of them: add it "
                               f"with `metrideck instruments add fluke123 {ctx.obj['fluke_port']}`, or "
                               f"leave --port out", ctx)
    # left on the context because the log needs it: its columns and its sidecar name the meter this
    # recording came from, and two Fluke 123s on one bench are two different meters
    ctx.obj["fluke_log_instrument"] = instrument.id
    return _connect(ctx, instrument, share=True)


def _switch_on(ctx: click.Context) -> None:
    """SO. A meter that is off does not identify itself, which the service needs before anything else, so only
    the direct path (and the simulated meter) can send it."""
    if ctx.obj["fluke_fake"]:
        Fluke123.switch_on(ctx.obj["fluke_port"], fake=True, fake_mode=_fake_mode())
        return
    if _registry_entry(ctx) is not None:
        # the switch-on is the 123's alone: a registered 199C, whose port `--direct` would find, is refused here
        # before any port is looked for, so nothing is sent to it
        raise click.UsageError(f"power on is for the Fluke 123 only: metrideck does not switch on "
                               f"{MODELS[ctx.obj['instrument'].model].display_name}", ctx)
    if not ctx.obj["fluke_direct"]:
        if ctx.obj["fluke_port"]:
            through_service = _service_instrument(ctx) is not None
        else:
            through_service = bool(_configured_meters())
        if through_service:
            raise click.UsageError(_SWITCH_ON_IS_DIRECT, ctx)
    port = _direct_port(ctx)
    refuse_port_held_by_service(port)
    Fluke123.switch_on(port)


class CliError(click.ClickException):
    """An error of its own words. Exit code 2: 1 is for a check that failed."""

    exit_code = 2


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


@contextlib.contextmanager
def saying_what_was_saved(saved: dict) -> Iterator[None]:
    """An error after some of the files were written names them: they are good, and they stay."""
    try:
        yield
    except (click.ClickException, DsoError, ValueError, OSError, ImportError) as e:
        if not saved:
            raise
        why = e.message if isinstance(e, click.ClickException) else e
        raise CliError(f"{why} (saved before that: {', '.join(str(v) for v in saved.values())})") from e


def _meter_command(fn=None, *, check: Callable[..., None] | None = None,
                   log_option: str | None = None):
    """Open the meter, run, close; map errors to exit codes without tracebacks. `check(arguments)` - or
    `check(ctx, arguments)`, whichever the checker takes - runs first, before the meter is opened, and
    refuses with a ValueError. `log_option` names the option that makes this command write a log: with it
    given, the meter is opened the way every log opens its instrument (L12), and that is decided before
    anything is opened either."""
    wants_ctx = check is not None and len(inspect.signature(check).parameters) == 2

    def decorate(fn):
        @functools.wraps(fn)
        @click.pass_context
        def wrapper(ctx: click.Context, *args, **kwargs):
            with _exit_codes(ctx):
                if check is not None:
                    check(ctx, kwargs) if wants_ctx else check(kwargs)
                opens_a_log = log_option is not None and kwargs.get(log_option)
                with (_log_meter(ctx) if opens_a_log else _open(ctx)) as meter:   # closed before any handler
                    fn(ctx, meter, *args, **kwargs)
        return wrapper

    return decorate if fn is None else decorate(fn)


@click.group()
@click.option("--port", envvar=_PORT_ENV, metavar="PORT",
              help=f"Serial port of the meter's optical cable, for example COM6 (default: ${_PORT_ENV}, which "
                   "-i overrides). The configured meter on that port is used through the service; any other "
                   "port is opened directly.")
@click.option("--direct", is_flag=True,
              help="Open the serial port given by --port directly, not through the MetriDeck service.")
@click.option("--fake", is_flag=True,
              help=f"Use the built-in simulated meter (no hardware, no port); ${_FAKE_MODE_ENV} is "
                   "scope (default), trend or roll.")
@click.pass_context
def fluke(ctx: click.Context, port, direct, fake):
    """Control a Fluke 123 ScopeMeter over its serial cable: metrideck fluke id

    The meter is the only configured one (metrideck instruments add fluke123 COM6), or the one named by
    metrideck -i NAME fluke ..., and is shared through the MetriDeck service. To open a serial port
    yourself: metrideck fluke --direct --port COM6 id

    --json goes before `fluke`: metrideck --json fluke readings
    """
    from_command_line = ctx.get_parameter_source("port") == click.core.ParameterSource.COMMANDLINE
    if ctx.obj["instrument_name"] is not None and not from_command_line:
        port = None                                     # -i NAME beats $METRIDECK_FLUKE_PORT
    ctx.obj["fluke_port"] = port
    ctx.obj["fluke_direct"] = direct or ctx.obj["direct"]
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
    if state.display_held:                                    # the words of `_note_held`, from the read we do anyway
        click.echo(HELD_MESSAGE, err=True)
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
    _note_held(meter)
    _show_readings(ctx, meter.readings(names or None))


# ---- captures ------------------------------------------------------------------------------------------

def write_fluke_csv(capture: Capture, path, inputs: tuple[str, ...] = _FLUKE123_LETTERS) -> None:
    """One row per sample. Each input is a separate download, so each has its own column group: time from
    the trigger, the value and, for a min/max capture, the minimum and maximum - labelled by the meter's
    letter for that channel, four groups for an ABCD capture of a four-channel 190. Rows run to the longer
    input; the shorter one's cells are left empty."""
    header: list[str] = []
    columns: list[list[str]] = []
    for channel, trace in sorted(capture.traces.items()):
        letter = inputs[channel - 1]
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
@click.argument("inputs", default="A", metavar="[A|B|AB]", callback=_capture_inputs_argument,
                type=_InputLetters(("A", "B", "AB")))
@click.option("--minmax", is_flag=True, help="Download the min/max record (not while TrendPlot is on).")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save samples as CSV.")
@click.option("--npz", "npz_path", type=click.Path(dir_okay=False), help="Save capture as NumPy .npz.")
@_meter_command(check=_check_capture_outputs)
def capture(ctx, meter: Fluke123, inputs, minmax, csv_path, npz_path):
    """Download the present trace of input A (default), B or both."""
    _note_held(meter)
    captured, settings = meter.capture(inputs, minmax=minmax)
    saved = {}
    with _output_files(npz_path and _npz_name(npz_path), csv_path) as part:
        if npz_path:
            npz_path = _npz_name(npz_path)
            captured.save(part(npz_path))
            saved["npz"] = npz_path
        if csv_path:
            write_fluke_csv(captured, part(csv_path), meter.profile.inputs)
            saved["csv"] = csv_path
    _emit(ctx, *_capture_report(meter, captured, saved, settings))


def _capture_report(meter: Fluke123, captured: Capture, saved: dict[str, str],
                    settings: dict[str, str] | None = None) -> tuple[dict, str]:
    """What a capture command prints, as data and as text: every captured channel named by the meter's
    own letter for it, and - in the panel's words - a partial sweep (hardware-notes 199C-7)."""
    data = {"triggered": captured.triggered, "timestamp": captured.timestamp.isoformat(), "channels": {}, **saved}
    letters = [_input_letter(meter, channel) for channel in sorted(captured.traces)]
    joined = f"{', '.join(letters[:-1])} and {letters[-1]}" if len(letters) > 2 else " and ".join(letters)
    lines = [f"captured {joined}" + ("" if captured.triggered else "  (NOT triggered)")]
    for channel, trace in sorted(captured.traces.items()):
        low, high = trace.envelope if trace.envelope is not None else (trace.volts, trace.volts)
        summary = {"points": len(trace.volts), "srate": trace.srate, "unit": trace.unit,
                   "min": float(low.min()), "max": float(high.max())}
        letter = _input_letter(meter, channel)
        data["channels"][letter] = summary
        lines.append(f"  {letter}: {summary['points']} points @ {format_eng(trace.srate, 'Sa/s')}, "
                     f"min {format_eng(summary['min'], trace.unit)}, max {format_eng(summary['max'], trace.unit)}")
    partial = (settings or {}).get("Fluke partial sweep")
    if partial:
        data["partial_sweep"] = partial
        lines.append(f"  partial sweep, {partial}")
    lines += [f"  saved {path}" for path in saved.values()]
    return data, "\n".join(lines)


# ---- TrendPlot -----------------------------------------------------------------------------------------

def _write_trend_csv(record: TrendRecord, path) -> None:
    """One row per time step, timed from the first pair; a cell without a value is left empty."""
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time_s", f"min [{record.unit}]", f"max [{record.unit}]"])
        for i, values in enumerate(zip_longest(record.minimum, record.maximum, fillvalue=np.nan)):
            writer.writerow([f"{i * record.step_s:.9g}", *("" if np.isnan(v) else f"{v:.6g}" for v in values)])


@fluke.group()
def trend():
    """TrendPlot: download a record or read its statistics."""


def _check_trend_download(ctx: click.Context, arguments: dict) -> None:
    """What to download, decided before the meter is opened: one command makes one export, and Plan 1's
    `--csv` still means one input's plain CSV. The inputs the advice names are the meter's: A|B|AB for a
    123, as they always were, and A to D for a Fluke 190 Series II."""
    channel, log_channels = arguments["channel"], arguments["log_channels"]
    csv_path, out_dir = arguments["csv_path"], arguments["out_dir"]
    letters = _trend_names(ctx)
    one = f"{', '.join(letters[:-1])} or {letters[-1]}" if len(letters) > 2 else " or ".join(letters)
    combo = "|".join((*letters, "".join(letters)))
    if csv_path and log_channels:
        raise ValueError("--csv and --log are two ways to export the same record: choose one")
    if out_dir and not log_channels:
        raise ValueError(f"--out is where --log writes: add --log {combo}")
    if channel is None and log_channels is None:
        raise ValueError(f"nothing to download: give a channel ({one}), or --log {combo} for the log")
    if channel and log_channels and channel.upper() != log_channels.upper():
        raise ValueError(f"--log {log_channels} is not the channel given ({channel}): give one of them, not two")


def _log_trend_download(ctx: click.Context, meter: Fluke123, channels: str, out_dir: str | None, *,
                        stop_recording: bool = False) -> None:
    """`trend download --log`: the recording as a log in the Library's log folder, and what the meter's clock
    means for its times."""
    from .desk.config import DeskConfig        # the log folder, as `capture` takes its captures folder

    folder = Path(out_dir) if out_dir else DeskConfig.load().logs_dir
    notices: list[str] = []
    csv_path = save_trend_log(meter, channels, folder, instrument=ctx.obj["fluke_log_instrument"],
                              on_notice=notices.append, stop_recording=stop_recording)
    sidecar = csv_path.with_suffix(".json")
    journal = csv_path.with_suffix(".events.jsonl")
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    # what was saved is what the sidecar holds: a channel the meter had no record for is left out, and said so
    saved = tuple(meta["channels"])
    grids = ", ".join(f"{channel} every {format_eng(entry['step_s'], 's')}, in {entry['unit']}"
                      for channel, entry in meta["channels"].items())
    data = {"log": str(csv_path), "sidecar": str(sidecar), "journal": str(journal), "channels": "".join(saved),
            "rows": meta["rows"], "time_source": meta["time_source"], "meter_minus_pc_s": meta["meter_minus_pc_s"]}
    if "time_note" in meta:      # review I4: a meter whose record stamp cannot be placed on its sample grid
        data["time_note"] = meta["time_note"]   # says so in JSON, in the sidecar and in the notice below
    if "left_out" in meta:       # a channel the meter had no record for: named, with why, in JSON and in the notice
        data["left_out"] = meta["left_out"]
    lines = [f"TrendPlot {' and '.join(saved)}: logged {meta['rows']} rows, {grids}",
             f"  saved {csv_path}", f"  and {sidecar}", f"  and {journal}"]
    if meta["time_source"] == "pc" and "time_note" not in meta:
        # a log whose times are all relative to each input's first step claims no clock, agreed or not
        lines.append("  times are this computer's clock")
    _emit(ctx, data, "\n".join(lines + notices))


@trend.command(cls=_TrendDownloadCommand)
@click.argument("channel", metavar="[A|B]", required=False, default=None, cls=_TrendChannelArgument,
                callback=_trend_channel_argument, type=_InputLetters(("A", "B")))
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False),
              help="Save as CSV: time_s from the first pair, min and max (empty where there is no value).")
@click.option("--log", "log_channels", metavar="A|B|AB", cls=_TrendLogOption, callback=_trend_log_argument,
              type=_InputLetters(("A", "B", "AB")),
              help="Save the recording as a log (a CSV, its JSON sidecar and its journal): "
                   "one row per sample time, both inputs side by side, each with its own "
                   "min and max.")
@click.option("--out", "out_dir", type=click.Path(file_okay=False),
              help="Where --log writes (default: the log folder, so the Library lists it).")
@click.option("--stop-recording", "stop_recording", is_flag=True, cls=_StopRecordingOption,
              help="A Fluke 199C that is recording its TrendPlot: download it anyway, which ends the recording. "
                   "Without this a recording meter is refused, and nothing is stopped.")
@_meter_command(check=_check_trend_download, log_option="log_channels")
def download(ctx, meter: Fluke123, channel, csv_path, log_channels, out_dir, stop_recording):
    """Download the TrendPlot record of input A or B (--log AB takes both, as one log)."""
    try:
        if log_channels:
            _log_trend_download(ctx, meter, log_channels.upper(), out_dir, stop_recording=stop_recording)
            return
        record = meter.trend(channel, stop_recording=True) if stop_recording else meter.trend(channel)
    except RecordingWouldStop as refused:
        # the refusal, and the one word that gets the download: the user asked for nothing ended, so nothing was
        raise RecordingWouldStop(f"{refused} (add --stop-recording to download it anyway; the recording ends)") \
            from refused
    pairs = max(len(record.minimum), len(record.maximum))
    whole = min(len(record.minimum), len(record.maximum))
    missing = pairs - whole + int((np.isnan(record.minimum[:whole]) | np.isnan(record.maximum[:whole])).sum())
    start, stamp = (None if when is None else when.isoformat()
                    for when in (record.meter_start, record.meter_stamp))
    # a 199C's stamp is its FIRST step (profiles.PROFILE_199C), so its newest pair is the first one plus the steps
    newest = stamp
    if meter.profile.trend_stamp == "start" and record.meter_start is not None and pairs:
        newest = (record.meter_start + timedelta(seconds=(pairs - 1) * record.step_s)).isoformat()
    data = {"channel": record.channel, "unit": record.unit, "step_s": record.step_s, "meter_start": start,
            "meter_stamp": stamp, "pairs": pairs, "nan": missing}
    lines = [f"TrendPlot {record.channel}: {pairs} pairs of {format_eng(record.step_s, 's')}, "
             f"{missing} without a value, in {record.unit}",
             f"  meter clock: first pair {start or 'unknown'}, newest pair {newest or 'unknown'}"]
    if csv_path:
        with _output_files(csv_path) as part:
            _write_trend_csv(record, part(csv_path))
        data["csv"] = csv_path
        lines.append(f"  saved {csv_path}")
    _emit(ctx, data, "\n".join(lines))


def _trend_statistics(meter: Fluke123) -> tuple[str, ...]:
    """The TrendPlot statistics of the meter this command reached: the maximum, average and minimum of each
    input and the moments they happened, which is what the 123's reading table names.

    Only the names this meter's own reading table has are asked for, so a model that names its readings by
    display slot (a Fluke 190 Series II's R1 to R4) is never handed the 123's statistic names - it has never
    answered those, and its refusal through them would say nothing about it. What it has instead is named."""
    names = tuple(name for name in _TREND_STATISTICS if name in meter.profile.reading_fields)
    if names:
        return names
    slots = tuple(meter.profile.reading_fields)
    joined = f"{', '.join(slots[:-1])} and {slots[-1]}" if len(slots) > 2 else " and ".join(slots)
    raise ProtocolError(f"{meter.display_name} has no TrendPlot statistics to read: its readings are {joined}, "
                        f"and which input each of those slots reads is the meter's to say; for those, "
                        f"metrideck fluke readings")


@trend.command()
@_meter_command
def stats(ctx, meter: Fluke123):
    """TrendPlot's maximum, average and minimum of each input, and when they happened (the times are
    seconds since midnight on the meter's clock)."""
    # A 199C has no statistics to ask for, and asking whether its TrendPlot is on is a question it hears: it is told
    # so first, before the meter is asked anything. A 123 and a 190 keep the order they always had.
    early = _trend_statistics(meter) if meter.profile.queries_stop_recording else None
    if not meter.trend_active():
        raise ProtocolError("TrendPlot is not on")
    _show_readings(ctx, meter.readings(early if early is not None else _trend_statistics(meter)))


# ---- screen --------------------------------------------------------------------------------------------

@fluke.command()
@click.argument("out", type=click.Path(dir_okay=False))
@_meter_command
def screen(ctx, meter: Fluke123, out):
    """Save the meter's screen to OUT as a PNG (takes about 20 s)."""
    path = str(meter.save_screenshot(out))
    _emit(ctx, {"path": path}, f"saved {path}")


# ---- setups --------------------------------------------------------------------------------------------

class _Register(click.ParamType):
    """A setup register of the meter this command line names: the registers its profile has (`store_registers`
    - 1 to 10 for a Fluke 120 family, 1 to 15 for a 190C or Series II) rather than the 123's ten
    whatever the meter was. The range is read at parse time from `-i` (or the sole configured Fluke meter),
    and the answer is Click's own `IntRange` of that range, so a 123's refusal of a register outside 1 to 10
    is the words it has always used, and the meter's own `_register` still bounds what reaches the wire."""
    name = "integer"

    def _profile(self, ctx: click.Context | None) -> FlukeProfile:
        if ctx is not None and getattr(ctx, "obj", None):
            if ctx.obj.get("instrument_name") is not None:
                return _named_fluke_profile(ctx)
            if not (ctx.obj.get("fluke_fake") or ctx.obj.get("fake") or ctx.obj.get("fluke_direct")
                    or ctx.obj.get("fluke_port")):
                meters = _configured_meters()
                if len(meters) == 1:
                    return PROFILES.get(meters[0].model, PROFILE_123)
        return _named_fluke_profile(ctx)

    def convert(self, value, param, ctx):
        registers = self._profile(ctx).store_registers
        return click.IntRange(registers[0], registers[-1]).convert(value, param, ctx)


class _QsRegister(_Register):
    """A setup register `QS` can read (`qs_registers`, falling back to `store_registers` for Click bounds)."""

    def convert(self, value, param, ctx):
        profile = self._profile(ctx)
        registers = profile.qs_registers or profile.store_registers
        return click.IntRange(registers[0], registers[-1]).convert(value, param, ctx)


_register = click.argument("register", type=_Register(), metavar="N")


@fluke.group()
def setup():
    """The meter's setup: show it, save and load files, use the meter's stored registers."""


@setup.command()
@click.option("--raw", is_flag=True, help="Also list every node's id and bytes.")
@click.option("--register", type=_QsRegister(), metavar="N",
              help="Describe the setup stored in register N instead of the present one.")
@_meter_command
def show(ctx, meter: Fluke123, raw, register):
    """Describe the present setup, or one stored in the meter (--register N)."""
    block = meter.setup(register)
    data: dict = {"text": block.text, "nodes": len(block.nodes)}
    if register is not None and meter.profile.qs_shows_live:
        warning = (f"a {meter.profile.display_name} answers QS {register} with its live setup, not with what "
                   f"register {register} holds: this is the setup the meter has now")
        data["warning"] = warning                   # --json: in the reply, so the JSON on stdout stays whole
        if not ctx.obj["json"]:
            click.echo(f"warning: {warning}", err=True)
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
    """Recall the setup in the meter's register N."""
    meter.recall_setup(register)
    _emit(ctx, {"command": "setup recall", "register": register}, f"setup recalled from register {register}")
    _note_held(meter)       # a Series II is left frozen by RS (p. 48); a 123 is never asked (review I2)


# ---- saved device memory --------------------------------------------------------------------------------

@fluke.group()
def memory():
    """Saved device memory: list occupied registers or recall and capture one."""


@memory.command(name="list")
@_meter_command
def memory_list(ctx, meter: FlukeScopeMeter):
    """List occupied memory registers stored on the meter."""
    entries = meter.list_memory_registers()
    data = {
        "registers": [
            {"register": entry.register, "readable": entry.readable, "text": entry.text, "nodes": entry.nodes,
             "settings": entry.settings}
            for entry in entries
        ]
    }
    if not entries:
        text = "no stored memory registers"
    else:
        lines = []
        for entry in entries:
            if not entry.readable:
                lines.append(f"register {entry.register:>2}: may hold a setup; this meter does not show what is in it")
                continue
            summary = entry.text or ", ".join(f"{k}={v}" for k, v in list(entry.settings.items())[:4])
            lines.append(f"register {entry.register:>2}: {entry.nodes} nodes"
                         + (f"  ({summary})" if summary else ""))
        text = "\n".join(lines)
    _emit(ctx, data, text)


@memory.command(name="recall")
@_register
@click.argument("inputs", default="A", metavar="[A|B|AB]", callback=_capture_inputs_argument,
                type=_InputLetters(("A", "B", "AB")))
@click.option("--minmax", is_flag=True, help="Download the min/max record after recalling.")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), help="Save recalled capture as CSV.")
@click.option("--npz", "npz_path", type=click.Path(dir_okay=False), help="Save recalled capture as NumPy .npz.")
@_meter_command(check=_check_capture_outputs)
def memory_recall(ctx, meter: FlukeScopeMeter, register, inputs, minmax, csv_path, npz_path):
    """Recall saved register N and capture its trace(s)."""
    captured, settings = meter.recall_and_capture(register, inputs, minmax=minmax)
    saved = {}
    with _output_files(npz_path and _npz_name(npz_path), csv_path) as part:
        if npz_path:
            npz_path = _npz_name(npz_path)
            captured.save(part(npz_path))
            saved["npz"] = npz_path
        if csv_path:
            write_fluke_csv(captured, part(csv_path), meter.profile.inputs)
            saved["csv"] = csv_path
    data, text = _capture_report(meter, captured, saved, settings)
    data["register"] = register
    _emit(ctx, data, f"recalled register {register}\n{text}")
    _note_held(meter)


# ---- settings -------------------------------------------------------------------------------------------

_NO_WRITABLE = "No settings of this meter can be set yet"


def _settings_model_id(ctx: click.Context) -> str:
    """The registry model id of the meter these arguments are for, decided before anything is opened:
    the one `-i` names, or the 123 this group drives by default (as `_named_fluke_profile` decides)."""
    if ctx.obj.get("instrument_name") is not None:
        selected = ctx.obj.get("instrument")
        if selected is not None and selected.model in PROFILES:
            return selected.model
    return _MODEL


def _settings_backup_dir(ctx: click.Context) -> Path:
    """`<captures_dir>/setup-backups/<instrument id>`: the desk config's captures folder, as `log` takes
    its log folder, under the id `_open` left on the context when it opened the meter - the instrument
    list's id through the service, the simulated meter's own id, and `<model id>-<port>` for a meter
    opened directly, from the same resolved target the opener used (review I7), never a second look at
    the registry."""
    from .desk.config import DeskConfig        # the captures folder, as `log` takes its log folder
    from .instruments.fluke.backups import setup_backup_dir
    ident = ctx.obj.get("fluke_backup_ident") or _MODEL    # `set` always opens through `_open` first
    return setup_backup_dir(DeskConfig.load().captures_dir, ident)


def _check_set(ctx: click.Context, kwargs) -> None:
    """`set`'s NAME VALUE pairs, checked before the meter is opened and nothing is sent: at least one
    complete pair, no name given twice, and names the model's table holds. Refused with a ValueError, as
    every refusal here is (exit 2)."""
    pairs = kwargs["pairs"]
    if not pairs:
        raise ValueError("settings are given as NAME VALUE pairs, and none were given (for example: "
                         "metrideck fluke set 'Trigger source' B)")
    if len(pairs) % 2:
        raise ValueError(f"settings are given as NAME VALUE pairs, and {len(pairs)} arguments is not a "
                         f"pair (for example: metrideck fluke set 'Trigger source' B)")
    given = list(pairs[0::2])
    duplicates = [name for name in dict.fromkeys(given) if given.count(name) > 1]
    if duplicates:
        raise ValueError(f"setting(s) given more than once: {', '.join(duplicates)}; give one value for "
                         f"each setting (for example: metrideck fluke set 'Trigger source' B)")
    names = writable_names(_settings_model_id(ctx))
    if not names:
        raise ValueError(_NO_WRITABLE)
    unknown = [name for name in dict.fromkeys(given) if name not in names]
    if unknown:
        raise ValueError(f"unknown or read-only setting(s): {', '.join(unknown)}; the settings of this "
                         f"meter are: {', '.join(names)}")


@fluke.command(name="set")
@click.argument("pairs", nargs=-1, metavar="NAME VALUE")
@_meter_command(check=_check_set)
def set_(ctx, meter: FlukeScopeMeter, pairs):
    """Change the meter's settings, one NAME VALUE pair each, as one write: the setup is read, saved to
    a backup, sent (PS) and read back. Values take the forms `fluke settings --choices` shows (200us,
    2V, 10, 0.5); a set is refused while AUTO is on, or while a TrendPlot is recording."""
    changes = dict(zip(pairs[0::2], pairs[1::2]))
    backup_dir = _settings_backup_dir(ctx)
    try:
        result = meter.set_settings(changes, backup_dir)
    except BaseException as e:
        # Finding 7: the write's phase and its backup, for every exception that leaves the transaction -
        # Ctrl+C and an override included - said before the exit-code mapping speaks for it. The phase
        # tells the caller whether nothing was sent or a setup awaits verification on the meter.
        phase = getattr(e, "phase", None)
        if phase is not None:
            click.echo(f"write phase: {phase}", err=True)
        backup = getattr(e, "backup", None)
        if backup is not None and str(backup) not in str(e):
            click.echo(f"backup: {backup}", err=True)     # the setup was saved before the write went out
        raise
    lines = [f"{name} = {value}" for name, value in result.settings.items()]
    lines.append(f"backup: {result.backup}")
    _emit(ctx, {"command": "set", "settings": result.settings, "backup": str(result.backup)},
          "\n".join(lines))


def _check_settings(ctx: click.Context, kwargs) -> None:
    """`settings` on a meter with no writable table: say so and exit 0, before anything is
    opened."""
    if not writable_names(_settings_model_id(ctx)):
        click.echo(_NO_WRITABLE)
        ctx.exit(0)


@fluke.command(name="settings")
@click.option("--choices", is_flag=True, help="List each writable setting with its current choices.")
@_meter_command(check=_check_settings)
def settings_(ctx, meter: FlukeScopeMeter, choices):
    """The settings this MetriDeck can change on this meter, in the order its table lists them."""
    writable = meter.writable_settings()
    if choices:
        _emit(ctx, {"command": "settings", "choices": writable},
              "\n".join(f"{name}: {', '.join(values)}" for name, values in writable.items()))
    else:
        _emit(ctx, {"command": "settings", "names": list(writable)}, "\n".join(writable))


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
_action("arm", "arm", "trigger armed / display running", "Arm the trigger or release HOLD / Replay.")
_action("freeze", "freeze", "display frozen (HOLD)", "Freeze the meter's display (HO).")
_action("trigger", "force_trigger", "trigger forced", "Force a trigger (TA).")
_action("reset", "reset", "meter reset", "Reset the meter.")


@fluke.command()
@click.argument("slot")
@click.argument("measurement")
@click.option("--source", default=None, help="Input source (A or B) when not prefixed in MEASUREMENT.")
@_meter_command
def reading(ctx, meter: FlukeScopeMeter, slot, measurement, source):
    """Configure a display reading slot (e.g. `fluke reading R1 Hz --source A` or `fluke reading R4 off`)."""
    backup_dir = _settings_backup_dir(ctx)
    result = meter.configure_reading(slot, measurement, backup_dir, source=source)
    lines = [f"{name} = {value}" for name, value in result.settings.items()]
    if result.backup is not None:
        lines.append(f"backup: {result.backup}")
    _emit(
        ctx,
        {"command": "reading", "slot": slot, "settings": result.settings,
         "backup": None if result.backup is None else str(result.backup)},
        "\n".join(lines),
    )


@fluke.command()
@click.option("--frame", "-f", type=int, default=None,
              help="Jump to replay frame index (0 = newest, -1..-99 = earlier frames; enters HOLD).")
@_meter_command
def replay(ctx, meter: FlukeScopeMeter, frame):
    """Query the 100-frame replay buffer or select a historical frame (`RP`)."""
    if frame is not None:
        meter.replay(frame)
    count, current = meter.replay_status()
    _emit(ctx, {"command": "replay", "frames": count, "index": current},
          f"replay buffer: {count} frame(s), current index {current}")


@fluke.command()
@_meter_command
def cursors(ctx, meter: FlukeScopeMeter):
    """Read active cursor measurements (`QM 61..76`) when cursors are enabled."""
    found = meter.cursor_readings()
    payload = {
        f"C{num}": {"number": num, "value": r.value, "source": r.source, "unit": r.unit, "valid": r.valid}
        for num, r in found.items()
    }
    if not found:
        _emit(ctx, {"command": "cursors", "readings": payload}, "cursors are off (no active cursor readings)")
        return
    lines = [
        f"C{num} ({r.source}): {r.value:g} {r.unit or ''}".rstrip() if r.value is not None
        else f"C{num} ({r.source}): --"
        for num, r in found.items()
    ]
    _emit(ctx, {"command": "cursors", "readings": payload}, "\n".join(lines))


@fluke.group()
def dmm():
    """Dedicated 4 mm multimeter (DMM) input on Fluke 190 Series II (2-channel)."""


@dmm.command(name="functions")
@click.pass_context
def dmm_functions(ctx):
    """List supported dedicated DMM functions and current clamp probe ratios."""
    funcs = {name: spec[3] for name, spec in DMM_FUNCTIONS_190.items()}
    probes = list(DMM_CURRENT_PROBES_190)
    lines = ["Functions: " + ", ".join(funcs), "Current probes (--probe): " + ", ".join(probes)]
    _emit(ctx, {"command": "dmm functions", "functions": funcs, "current_probes": probes}, "\n".join(lines))


@dmm.command(name="set")
@click.argument("function")
@click.option("--relative", is_flag=True, help="Enable DMM relative mode (also exposes QM 19).")
@click.option("--probe", default=None, help="Current clamp ratio for A DC/AC/AC+DC (e.g. '1 V/A', '100 mV/A').")
@_meter_command
def dmm_set(ctx, meter: FlukeScopeMeter, function, relative, probe):
    """Switch to the dedicated DMM input with FUNCTION (e.g. 'V DC', 'Ohms', 'Continuity', 'Diode', 'Temp C')."""
    backup_dir = _settings_backup_dir(ctx)
    result = meter.set_dmm(function, backup_dir, relative=relative, probe=probe)
    lines = [f"{name} = {value}" for name, value in result.settings.items() if name.startswith("DMM") or name == "View"]
    if result.backup is not None:
        lines.append(f"backup: {result.backup}")
    _emit(
        ctx,
        {"command": "dmm set", "settings": result.settings,
         "backup": None if result.backup is None else str(result.backup)},
        "\n".join(lines),
    )


@dmm.command(name="read")
@click.option("--function", "-f", default=None, help="Configure this DMM function before reading.")
@click.option("--relative", is_flag=True, help="Enable DMM relative mode when configuring --function.")
@click.option("--probe", default=None, help="Current clamp ratio when configuring a current --function.")
@_meter_command
def dmm_read(ctx, meter: FlukeScopeMeter, function, relative, probe):
    """Read the dedicated DMM input (`QM 11` absolute, `QM 19` relative when enabled)."""
    if function is not None:
        meter.set_dmm(function, _settings_backup_dir(ctx), relative=relative, probe=probe)
        time.sleep(0.35)
    found = meter.dmm_reading()
    payload = {
        k: {"value": r.value, "source": r.source, "unit": r.unit, "valid": r.valid}
        for k, r in found.items()
    }
    lines = [
        f"{k}: {r.value:g} {r.unit or ''}".rstrip() if r.value is not None else f"{k}: --"
        for k, r in found.items()
    ]
    _emit(ctx, {"command": "dmm read", "readings": payload}, "\n".join(lines))


@dmm.command(name="exit")
@_meter_command
def dmm_exit(ctx, meter: FlukeScopeMeter):
    """Exit dedicated DMM mode back to Scope view."""
    backup_dir = _settings_backup_dir(ctx)
    result = meter.exit_dmm(backup_dir)
    lines = [f"View = {result.settings.get('View', 'Scope')}"]
    if result.backup is not None:
        lines.append(f"backup: {result.backup}")
    _emit(
        ctx,
        {"command": "dmm exit", "settings": result.settings,
         "backup": None if result.backup is None else str(result.backup)},
        "\n".join(lines),
    )


@fluke.command()
@click.argument("state", type=click.Choice(("lock", "unlock"), case_sensitive=False), metavar="lock|unlock")
@_meter_command
def keypad(ctx, meter: Fluke123, state):
    """Lock the meter's keypad (F4 stays live) or unlock it."""
    locked = state == "lock"
    meter.keypad(locked)
    _emit(ctx, {"command": "keypad", "locked": locked},
          "keypad locked (F4 stays live)" if locked else "keypad unlocked")


_SAMPLES_190_ALIASES: dict[str, str] = {
    "fast": "glitch detect",
    "300": "glitch detect",
    "glitch": "glitch detect",
    "normal": "normal",
    "full": "normal",
    "smooth": "smooth",
}


@fluke.command()
@click.argument(
    "mode",
    required=False,
    type=click.Choice(["fast", "300", "glitch", "normal", "full", "smooth"], case_sensitive=False),
)
@_meter_command()
def samples(ctx, meter: FlukeScopeMeter, mode):
    """Show or switch the waveform capture depth of a Fluke 190-2ch or 199C (`fast`/300, `normal`, `smooth`;
    `full` on a 190-2ch only). A 199C in AUTO is refused, as `fluke set` is: turn AUTO off on the meter first."""
    family = meter.profile.setup_map
    if family not in ("190-2ch", "199c"):
        raise click.UsageError(f"samples is not available on {meter.display_name}", ctx)
    if family == "199c" and mode is not None and mode.lower() == "full":
        # hardware-notes 199C-7: node 35 is the 199C's only depth choice; it has no record-length node
        raise click.UsageError("the 199C has no Full record length: use normal (up to 3,000 samples per input)",
                               ctx)
    if mode is None:
        settings = meter.settings()
        acq = settings.get("Acquisition", "unknown")
        if family == "199c":
            desc = (
                "300 min/max pairs per input" if acq == "glitch detect"
                else "up to 3,000 16-bit samples per input, depending on the timebase" if acq in ("normal", "smooth")
                else acq
            )
        else:
            desc = (
                "300 pts/ch (Glitch detect min/max)" if acq == "glitch detect"
                else "3,000 / 10,000 pts/ch (16-bit Normal/Full)" if acq in ("normal", "smooth")
                else acq
            )
        _emit(ctx, {"command": "samples", "acquisition": acq}, f"Acquisition = {acq} ({desc})")
        return
    acq = _SAMPLES_190_ALIASES[mode.lower()]
    result = meter.set_settings({"Acquisition": acq}, _settings_backup_dir(ctx))
    got = result.settings.get("Acquisition", acq)
    lines = [f"Acquisition = {got}"]
    if result.backup is not None:
        lines.append(f"backup: {result.backup}")
    _emit(
        ctx,
        {"command": "samples", "acquisition": got,
         "backup": None if result.backup is None else str(result.backup)},
        "\n".join(lines),
    )


@fluke.command()
@click.argument("state", type=click.Choice(("on", "off"), case_sensitive=False), metavar="on|off")
@click.pass_context
def power(ctx, state):
    """Switch the meter off, or on again (it only switches on while on its power adapter).

    A meter that is off hears nothing but the switch-on command, at 1200 baud, so `on` does not look for
    the meter first, and needs --direct --port: the service cannot reach a meter that is off. Following the
    manual; not yet verified on a real meter.
    """
    on = state.lower() == "on"
    with _exit_codes(ctx):
        if on:
            _switch_on(ctx)
        else:
            with _open(ctx) as meter:
                meter.power_off()               # the meter is then off and at 1200 baud: closing sends nothing
        _emit(ctx, {"command": "power", "on": on}, "meter switched on" if on else "meter switched off")


def _require_yes(ctx: click.Context, param: click.Parameter, yes: bool) -> bool:
    """Checked while the arguments are parsed, so a refusal happens before the meter is even opened."""
    if not yes and not ctx.resilient_parsing:
        raise click.UsageError(_CLEAR_MEMORY_WARNING, ctx)
    return yes


def _refuse_clear_memory(ctx: click.Context, arguments: dict) -> None:
    """I3: a Series II has no `CM` in its command list and Plan 5 keeps the eraser away from one, so the
    command is refused here - before a meter is opened, so not one byte of it can reach the wire - and again
    at the meter layer, for a caller that is not the command line. A Fluke 123 is unchanged."""
    profile = _named_fluke_profile(ctx)
    if not profile.has_clear_memory:
        raise ValueError(f"clear-memory is not offered for a {profile.display_name}: nothing was sent. This MetriDeck does "
                         f"not erase the memories of a meter whose setups and records it does not manage")


@fluke.command(name="clear-memory")
@click.option("--yes", is_flag=True, callback=_require_yes, help="Really erase the meter's memories.")
@_meter_command(check=_refuse_clear_memory)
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


# ---- metrideck -i NAME capture / measure / watch --------------------------------------------------

# command name -> its Fluke implementation, called as fn(ctx, config, **the command's arguments) with nothing
# opened yet: it refuses what it cannot do, then opens the meter itself.
FLUKE_VARIANTS: dict[str, Callable[..., None]] = {}


def fluke_variant(command_name: str):
    """Register the function as what `metrideck -i <a Fluke> <command_name>` runs."""
    def register(fn):
        FLUKE_VARIANTS[command_name] = fn
        return fn

    return register


def fluke_channel(ctx: click.Context, value: str) -> str:
    """A CHANNEL argument to a Fluke command, as the meter's own input letter: the letter itself, or its
    number in the model's input order, or `ch<number` - A/a/1/ch1 for a 123's first input, and up to
    D/4/ch4 on a four-channel 190 Series II. The refusal names the letters the meter in question has."""
    letters = _meter_letters(ctx)
    key = value.lower()
    letter = next((known for known in letters if known.lower() == key), None)
    if letter is None:
        letter = next((known for position, known in enumerate(letters)
                       if key in (str(position + 1), f"ch{position + 1}")), None)
    if letter is None:
        quoted = f"{', '.join(letters[:-1])} or {letters[-1]}" if len(letters) > 2 else " or ".join(letters)
        numbers = ", ".join(str(n + 1) for n in range(len(letters)))
        channels = ", ".join(f"ch{n + 1}" for n in range(len(letters)))
        raise click.BadParameter(f"channel must be {quoted} (or {numbers}, {channels}), got {value!r}")
    return letter


def _refuse_options(ctx: click.Context, given: dict[str, bool]) -> None:
    model = _named_fluke_model(ctx)
    named = model.display_name if model is not None else "Fluke 123"
    for option, used in given.items():
        if used:
            raise click.UsageError(f"{option} is not available on a {named}", ctx)


def _reading_names(ctx: click.Context, channel: str, items: tuple[str, ...]) -> list[str]:
    unknown = [item for item in items if item.lower() not in _ITEMS]
    if unknown:
        model = _named_fluke_model(ctx)
        named = model.display_name if model is not None else "Fluke 123"
        raise ValueError(f"unknown {named} item {', '.join(map(repr, unknown))}; "
                         f"choose from {', '.join(_ITEMS)}")
    return [f"{channel}.{item.lower()}" for item in items]


def _reading_line(name: str, value: float | None, equals: str) -> str:
    """`A main = 0.361`. A bare number: a reading comes without a unit, and the setup's decoded settings give
    ranges, not what each reading measures."""
    channel, item = name.split(".")
    return f"{channel} {item}{equals}{'--' if value is None else format(value, '.9g')}"


def _off_input(meter: Fluke123) -> str | None:
    """The input this command may drop when it is off: its second input, and only for a model whose profile
    allows that fallback (`b_off_fallback`). None means the meter's refusal stands."""
    profile = meter.profile
    return profile.inputs[1] if profile.b_off_fallback and len(profile.inputs) > 1 else None


def _off_waveforms(meter: Fluke123, letter: str) -> tuple[str, ...]:
    """The QW commands whose refusal can be the evidence that `letter` is off: its present trace and its
    min/max record, from the profile."""
    profile = meter.profile
    return tuple(f"QW {traces[letter]}" for traces in (profile.normal_trace, profile.minmax_trace)
                 if letter in traces)


def _input_is_off(meter: Fluke123, letter: str) -> bool:
    """The manual: an input has readings only while it is on, so a refused reading of it is the evidence that
    it is off."""
    try:
        meter.reading(f"{letter}.main")
    except FlukeRejected as e:
        return e.ack == _NOT_AVAILABLE
    return False


def _capture_inputs(meter: Fluke123) -> Capture:
    """Every input the meter has, or its first alone if its second is off (a fallback only a 123's profile
    allows). Any other refusal or failure is the caller's."""
    return _capture_inputs_with_settings(meter)[0]


def _capture_inputs_with_settings(meter: Fluke123) -> tuple[Capture, dict[str, str]]:
    """`_capture_inputs`, with the settings the capture was taken under."""
    inputs = meter.profile.inputs
    try:
        return meter.capture("".join(inputs))
    except FlukeRejected as e:
        letter = _off_input(meter)
        if (letter is None or e.command not in _off_waveforms(meter, letter)
                or e.ack != _NOT_AVAILABLE or not _input_is_off(meter, letter)):
            raise
    captured = meter.capture(inputs[0])
    click.echo(f"{letter} not captured: channel {letter} is off", err=True)
    return captured


@fluke_variant("capture")
def _instrument_capture(
    ctx: click.Context,
    config: InstrumentConfig,
    csv_path,
    npz_path,
    plot_path,
    wait,
    points,
    out_path=None,
    storage_format="auto",
):
    from .storage import resolve_storage_format, save_capture_data

    defaults = {param.name: param.get_default(ctx) for param in ctx.command.params}
    _refuse_options(ctx, {"--points": points != defaults["points"], "--wait": wait != defaults["wait"]})
    data_target = out_path or npz_path
    use_fmt = "npz" if (npz_path and not out_path and storage_format == "auto") else storage_format
    _check_capture_outputs({"npz_path": data_target, "csv_path": csv_path})
    # Pre-flight format validation BEFORE opening the meter (M2)
    if data_target:
        try:
            resolve_storage_format(use_fmt, 0, path_hint=data_target)
        except (ImportError, ValueError) as exc:
            raise CliError(str(exc)) from exc
    with _open_instrument(ctx, config) as meter:
        _note_held(meter)
        captured, settings = _capture_inputs_with_settings(meter)
    saved = {}
    with saying_what_was_saved(saved):
        if data_target:
            if npz_path and not out_path and storage_format == "auto":
                npz_path = _npz_name(npz_path)
                # the npz first: it is never lost to a later error, and a file it replaces not to a failed write
                save_capture_data(captured, npz_path, fmt="npz")
                saved["npz"] = npz_path
            else:
                try:
                    saved_p, _fmt, _notice = save_capture_data(captured, data_target, fmt=use_fmt)
                except (ImportError, ValueError) as exc:
                    raise CliError(str(exc)) from exc
                saved["npz" if (npz_path and _fmt == "npz") else "saved"] = str(saved_p)
        if plot_path:
            captured.plot(plot_path)
            saved["plot"] = plot_path
        if csv_path:
            write_fluke_csv(captured, csv_path, meter.profile.inputs)
            saved["csv"] = csv_path
    _emit(ctx, *_capture_report(meter, captured, saved, settings))


@fluke_variant("measure")
def _instrument_measure(ctx: click.Context, config: InstrumentConfig, channel, items, computed, enable):
    _slot_readings_refusal(ctx)
    _refuse_options(ctx, {"--computed": computed, "--enable": enable})
    names = _reading_names(ctx, channel, items)
    with _open_instrument(ctx, config) as meter:
        values = meter.readings(names)
    _emit(ctx, values, "\n".join(_reading_line(name, value, " = ") for name, value in values.items()))


@fluke_variant("watch")
def _instrument_watch(ctx: click.Context, config: InstrumentConfig, channel, items, every, count, computed):
    _slot_readings_refusal(ctx)
    _refuse_options(ctx, {"--computed": computed})
    names = _reading_names(ctx, channel, items)
    with _open_instrument(ctx, config) as meter:
        n = 0
        while count == 0 or n < count:
            values = meter.readings(names)
            stamp = time.strftime("%H:%M:%S")
            _emit(ctx, {"time": stamp, **values},
                  f"{stamp}  " + "  ".join(_reading_line(name, value, "=") for name, value in values.items()))
            n += 1
            if count == 0 or n < count:
                time.sleep(every)
