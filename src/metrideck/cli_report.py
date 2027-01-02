"""`metrideck report`: a report of any saved record or test run, without the desktop app."""
from __future__ import annotations

import json
from pathlib import Path

import click

from .cli_fluke import CliError


def _sections(ctx: click.Context, param: click.Parameter, value: tuple[str, ...]) -> tuple[str, ...]:
    """Checked here and not by a `click.Choice`: the names are in a module that takes long to load."""
    from .records.report import SECTIONS

    for key in value:
        if key not in SECTIONS:
            raise click.BadParameter(f"there is no section {key!r} (there are: {', '.join(SECTIONS)})", ctx, param)
    return value


@click.command()
@click.argument("records", nargs=-1, metavar="[RECORD]...")
@click.option("--list", "show_list", is_flag=True, help="List the saved records, newest first, and write no report.")
@click.option("--group", "whole_groups", is_flag=True,
              help="Add everything else that was taken in the same Capture all or log.")
@click.option("--name", default=None, help="Name of the report (default: the newest record's).")
@click.option("--out", "out_dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Folder to make the report's folder in (default: the app's reports folder).")
@click.option("--with", "include", multiple=True, metavar="SECTION", callback=_sections,
              help="Include a section. Can be given more than once.")
@click.option("--without", "exclude", multiple=True, metavar="SECTION", callback=_sections,
              help="Leave a section out. Can be given more than once.")
@click.option("--captures-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Override the Library captures folder.")
@click.pass_context
def report(ctx: click.Context, records, show_list, whole_groups, name, out_dir, include, exclude, captures_dir):
    """Write an Excel report of saved captures, LCR sweeps and batches, and logs, or the report of a test run.

    RECORD is a file, or the name of a record in the Library or the logs folder. The log a capture was taken in is
    added by itself. Sections are the ones ticked in the Report tab, changed by --with and --without: details, setup,
    key_numbers, waveform_chart, waveform_overlay, analyses, spectrum_chart, histogram_chart, full_events, generator,
    links.

    If RECORD is the folder of a test run, or its name in the runs folder, its report.html and report.xlsx are written
    again: into that folder, or with --out into another one. Test runs take none of the other options.
    """
    from .config import DeskConfig
    from .records.find import (LogRecord, RecordNotFound, file_of, find_record, find_run, gather, kind_of, list_records,
                               list_runs, report_name)
    from .records.library import Library, safe_name
    from .records.report import export_report, selection

    if show_list and records:
        raise click.UsageError("--list takes no RECORD", ctx)
    if not show_list and not records:
        raise click.UsageError("name at least one RECORD (metrideck report --list shows them)", ctx)
    if name is not None and not name.strip():
        raise click.UsageError("--name cannot be empty", ctx)
    if both := sorted(set(include) & set(exclude)):
        raise click.UsageError(f"both --with and --without {', '.join(both)}", ctx)

    config = DeskConfig.load()
    library = Library(captures_dir or config.captures_dir)
    as_json = ctx.obj["json"]
    runs = [folder for text in records if (folder := find_run(text, config.runs_dir)) is not None]
    if runs:
        if len(runs) < len(records):
            raise click.UsageError("a test run has a report of its own: name either test runs or other records", ctx)
        if whole_groups or name is not None or include or exclude or captures_dir:
            raise click.UsageError("the report of a test run takes no option but --out", ctx)
        _reports_of_runs(runs, out_dir, as_json)
        return
    try:
        # files need no look through the library, which can be long
        saved = list_records(library, config.logs_dir) if (
            show_list or whole_groups or not all(Path(r).is_file() for r in records)) else []
        if show_list:
            test_runs, left_out = list_runs(config.runs_dir)
            for why in left_out:
                click.echo(f"warning: left out {why}", err=True)
            if as_json:
                click.echo(json.dumps([{"kind": kind_of(r), "name": r.name, "created": r.created.isoformat(),
                                        "file": str(file_of(r)), "error": r.error or None} for r in saved]
                                      + [{"kind": "run", "name": r.id, "created": r.started, "file": str(r.folder),
                                          "error": None, "verdict": r.verdict} for r in test_runs], indent=2))
            else:
                click.echo("\n".join(f"{r.created_label[:19]}  {kind_of(r):<8} {r.name}  ({file_of(r).name})"
                                     + ("  [cannot be read]" if r.error else "") for r in saved)
                           or "no saved records")
                if test_runs:
                    click.echo("\nTest runs:\n" + "\n".join(f"{r.id}  {r.verdict}{' (simulated)' if r.simulated else ''}"
                                                            for r in test_runs))
            return
        chosen = [find_record(text, saved) for text in records]
        contents = gather(chosen, saved, whole_groups=whole_groups)
        for why in contents.left_out:
            click.echo(f"warning: left out {why}", err=True)
        for capture in contents.captures:
            if capture.damaged:
                click.echo(f"warning: {capture.damaged}", err=True)
        in_it = [*contents.captures, *contents.sweeps, *contents.batches] or [
            r for r in chosen if isinstance(r, LogRecord)]
        title = name.strip() if name is not None else report_name(in_it)
        sections = selection(config.report_sections) | dict.fromkeys(include, True) | dict.fromkeys(exclude, False)
        folder = export_report(contents.captures, name=title, sections=sections,
                               reports_dir=out_dir or config.reports_dir, lcr_sweeps=contents.sweeps,
                               lcr_batches=contents.batches, log_csvs=contents.logs)
    except (RecordNotFound, OSError, ValueError) as e:
        raise CliError(str(e)) from e
    workbook = folder / f"{safe_name(title)}.xlsx"
    if as_json:
        click.echo(json.dumps({"name": title, "folder": str(folder), "workbook": str(workbook),
                               "captures": [str(r.npz) for r in contents.captures],
                               "sweeps": [str(r.path) for r in contents.sweeps],
                               "batches": [str(r.path) for r in contents.batches],
                               "logs": [str(p) for p in contents.logs], "left_out": contents.left_out}, indent=2))
        return
    counts = [f"{len(items)} {one if len(items) == 1 else many}" for items, one, many in (
        (contents.captures, "capture", "captures"), (contents.sweeps, "LCR sweep", "LCR sweeps"),
        (contents.batches, "LCR batch", "LCR batches"), (contents.logs, "log", "logs")) if items]
    click.echo(f"report of {', '.join(counts)} -> {workbook}")


def _reports_of_runs(folders: list[Path], out_dir: Path | None, as_json: bool) -> None:
    """Into each run's own folder, or into `out_dir`, under the names of the runs."""
    from .records.run_record import RunRecord
    from .records.run_report import write_excel, write_html

    answers = []
    try:
        for folder in folders:
            record = RunRecord.load(folder)
            html, excel = (None, None) if out_dir is None else (out_dir / f"{folder.resolve().name}{end}" for end in (".html", ".xlsx"))
            answers.append({"run": record.id, "verdict": record.verdict, "folder": str(folder), "html": str(write_html(record, html)),
                            "workbook": str(write_excel(record, excel))})
    except (OSError, ValueError) as e:
        raise CliError(str(e)) from e
    if as_json:
        click.echo(json.dumps(answers, indent=2))
    else:
        click.echo("\n".join(f"report of {a['run']} ({a['verdict']}) -> {a['html']}, {a['workbook']}" for a in answers))
