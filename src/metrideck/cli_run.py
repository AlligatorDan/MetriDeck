"""`metrideck run`: a test plan on the bench, or on simulators."""
from __future__ import annotations

import contextlib
import json
import signal
import sys
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from .cli_fluke import CliError, _exit_codes

if TYPE_CHECKING:
    from .records.run_record import RunRecord
    from .runner.check import CheckedPlan, CheckedStep
    from .runner.run import Runner

_WORDS = {"passed": "PASS ", "failed": "FAIL ", "error": "ERROR", "aborted": "STOP ", "done": "done "}


def _bindings(ctx: click.Context, param: click.Parameter, given: tuple[str, ...]) -> dict[str, str]:
    found: dict[str, str] = {}
    for text in given:
        role, equals, instrument = (part.strip() for part in text.partition("="))
        if not (equals and role and instrument):
            raise click.BadParameter(f"{text!r}: expected ROLE=INSTRUMENT", ctx, param)
        if role in found:
            raise click.BadParameter(f"{role} is given twice", ctx, param)
        found[role] = instrument
    return found


def _fits(text: str, *, err: bool = False) -> str:
    """As the output can take it. A Windows pipe (cp1252) has no ohm sign, and that must not cost the result of a run."""
    encoding = getattr(sys.stderr if err else sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        text = text.replace("Ω", "ohm").encode(encoding, "replace").decode(encoding)
    return text


def _say(text: str, *, err: bool = False) -> None:
    click.echo(_fits(text, err=err), err=err)


@click.command()
@click.argument("plan", type=click.Path(exists=True, dir_okay=False))
@click.option("--check", "only_check", is_flag=True, help="Only look for mistakes. No instrument is opened or switched.")
@click.option("--bind", "bindings", multiple=True, metavar="ROLE=INSTRUMENT", callback=_bindings,
              help="Which instrument plays a role (default: the one with the role's name). Can be given more than once.")
@click.option("--bench", type=click.Path(exists=True, dir_okay=False), help="A file with such bindings; --bind goes first.")
@click.option("--fake", is_flag=True, help="Simulated instruments. A role without an instrument gets one that suits it.")
@click.option("--sim", type=click.Path(exists=True, dir_okay=False), metavar="FILE",
              help="With --fake: what the simulated instruments read, and which faults happen when.")
@click.option("--uut", default="", metavar="NAME", help="What is tested, such as its serial number: for the record.")
@click.option("--operator", default="", metavar="NAME", help="Who tests it: for the record.")
@click.option("--out", "out_dir", type=click.Path(file_okay=False, path_type=Path), default=None, metavar="DIR",
              help="Where the folder of the run goes (default: MetriDeck\\runs in the documents folder).")
@click.option("--junit", type=click.Path(dir_okay=False, path_type=Path), default=None, metavar="FILE",
              help="Write the result as JUnit XML, too, for a CI system.")
@click.pass_context
def run(ctx: click.Context, plan: str, only_check: bool, bindings: dict[str, str], bench: str | None, fake: bool, sim: str | None,
        uut: str, operator: str, out_dir: Path | None, junit: Path | None) -> None:
    """Carry out a test plan: a YAML file with the steps of a board test. So far only on simulators (--fake).

    The whole plan is checked first. Everything that is wrong with it is listed with its line, and nothing is switched.
    However the run ends, what it has switched on is switched off again. Ctrl-C stops it; a second Ctrl-C is an Emergency
    Abort, which uses the Safe State of the whole bench. So does a guard of the plan whose reading is not good.

    \b
    Exit codes: 0 passed, or done without a check; 1 a limit was not met; 2 something did not work, or a
    guard tripped; 130 stopped by a person.
    """
    from .runner.bind import load_bench
    from .runner.check import check_plan, problems_as_json
    from .runner.faults import load_simulation
    from .runner.fields import PlanError
    from .runner.plan import load_plan

    as_json, fake = bool(ctx.obj["json"]), bool(fake or ctx.obj.get("fake"))
    if not (only_check or fake):
        raise click.UsageError("a plan can only be carried out on simulators so far: add --fake, or --check to look for "
                               "mistakes with your own instruments", ctx)
    if sim and not fake:
        raise click.UsageError("--sim says what simulated instruments read: it needs --fake", ctx)
    if only_check and (uut or operator or out_dir or junit):
        raise click.UsageError("--check carries nothing out, so it takes no --uut, --operator, --out or --junit", ctx)
    with _exit_codes(ctx):
        try:
            loaded = load_plan(plan)
            if unknown := [role for role in bindings if role not in loaded.roles]:
                raise CliError(f"--bind: the plan has no role {unknown[0]!r} (it has: {', '.join(loaded.roles) or 'none'})")
            checked = check_plan(loaded, {**(load_bench(bench) if bench else {}), **bindings}, fake=fake,
                                 can_answer=sys.stdin.isatty() and not as_json)
            simulation = load_simulation(sim, checked) if sim else None
        except PlanError as exc:
            if as_json:
                click.echo(json.dumps(problems_as_json(exc), indent=2))
            else:
                _say("\n".join(f"error: {line}" for line in str(exc).splitlines()), err=True)
            ctx.exit(2)
        if only_check:
            _say(json.dumps({"ok": True, **checked.to_json()}, indent=2) if as_json else "\n".join(_shown(checked)))
            return
        from .runner.junit import write_junit
        from .runner.run import Runner

        runner = Runner(checked, uut=uut, operator=operator, runs_dir=out_dir, ask=None if fake else _ask,
                        on_event=None if as_json else _progress(checked), simulation=simulation)
        with _ctrl_c(runner):
            record = runner.run()
        try:                                        # the file first, whatever becomes of the printing; and the result is
            if junit is not None:                   # printed, whatever becomes of the file
                write_junit(record, junit)
        finally:                                    # (JSON in ASCII, which every output takes)
            _say(json.dumps(record.to_json(), indent=2) if as_json else "\n".join(_result(record)))
        ctx.exit(record.exit_code)


@contextlib.contextmanager
def _ctrl_c(runner: Runner) -> Iterator[None]:
    """The first one stops the run once the request to the instrument that is under way has its answer: cut off in the middle,
    the connection would be of no more use, and it is needed to switch off. The second one is an Emergency Abort."""
    def pressed(_signal: int, _frame: object) -> None:
        if runner.stopping:
            runner.emergency_abort()
            return
        runner.stop()
        if runner.asking:
            raise KeyboardInterrupt

    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = signal.signal(signal.SIGINT, pressed)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def _ask(text: str, question: bool) -> bool | None:
    try:
        if question:
            return click.confirm(_fits(f"{text}  Passed?"), default=None)
        click.prompt(_fits(f"{text}  (Enter when it is done)"), default="", show_default=False)
        return True
    except click.Abort:
        return None


def _progress(checked: CheckedPlan) -> Any:
    width = min(max((len(s.name) for s in (*checked.steps, *checked.teardown)), default=0), 48)
    what = {s.name: f"{s.action.name} {s.action}" for s in (*checked.steps, *checked.teardown)}

    def show(event: Mapping[str, Any]) -> None:
        from .records.run_record import Value

        if event["event"] == "step_ended":
            said = event["why"] or ", ".join(str(Value(**v)) for v in event["values"]) or what[event["step"]]
            _say(f"{_WORDS.get(event['status'], event['status'])} {event['step']:<{width}}  {said}")
        elif event["event"] == "retry":
            _say(f"again {event['step']:<{width}}  {event['why']}")
        elif event["event"] == "trip":
            _say(f"TRIP  {event['reason']}: {event['why']}. The Safe State of the whole bench was asked for")
        elif event["event"] == "note":
            _say(f"note: {event['text']}", err=True)
    return show


def _result(record: RunRecord) -> list[str]:
    retried = [s.name for s in record.steps if s.passed_on_retry]
    lines = [f"{record.verdict}: {record.plan}{f', {record.uut}' if record.uut else ''}{f'. {record.why}' if record.why else ''}"]
    if retried:
        lines.append(f"Passed only when it was repeated: {', '.join(retried)}")
    if record.outputs:
        words = {"may_be_on": "MAY STILL BE ON", "unconfirmed": "switched off, but not confirmed: look at it"}
        lines.append("Outputs: " + ", ".join(f"{o.name} {words.get(o.state, o.state)}" for o in record.outputs.values()))
    if record.guards:
        lines.append("Guards: " + ", ".join(map(str, record.guards)))
    if record.not_safe:
        lines.append("The Safe State was not confirmed, so do not rely on it: look at the bench.")
    elif record.trip is not None:
        lines.append(f"Supplies, loads and boards {'would stay' if record.simulated else 'stay'} locked until each is enabled again.")
    lines.append(f"Record: {record.folder}")
    if record.simulated:
        lines.append(f"These were simulated instruments, which read what {record.sim} says: the result says nothing about a board."
                     if record.sim else "These were simulated instruments, and without --sim they know nothing of a board: the "
                                        "verdict means nothing.")
    return lines


def _shown(checked: CheckedPlan) -> list[str]:
    def listed(steps: tuple[CheckedStep, ...]) -> list[str]:
        width = min(max((len(s.name) for s in steps), default=0), 48)
        return [f"  {s.name:<{width}}  {s.action.name} {s.action}" + _on_fail(s) for s in steps]

    lines = [f"{checked.plan.name}: no mistakes found{' (on simulators)' if checked.simulated else ''}. Nothing was switched."]
    if checked.roles:
        width = max(map(len, checked.roles))
        lines += ["Roles:", *(f"  {name:<{width}}  {role.instrument}: {role.model.display_name}"
                              + (f", {role.channel}" if role.channel else "") for name, role in checked.roles.items())]
    if checked.guards:
        lines += ["Guards:", *(f"  {g.guard.read} {g.guard.limits}, or {g.guard.trip}" for g in checked.guards)]
    lines += [f"Steps ({len(checked.steps)}):", *listed(checked.steps)]
    if checked.teardown:
        lines += ["Teardown:", *listed(checked.teardown)]
    if not checked.checks_anything:
        lines.append("Note: no step has a limit, so a run of this plan can be done, but never passed.")
    return lines


def _on_fail(step: CheckedStep) -> str:
    if step.planned.retries:
        return f" (up to {step.planned.retries} more {'try' if step.planned.retries == 1 else 'tries'})"
    return " (goes on if it fails)" if step.action.can_fail and step.planned.on_fail == "continue" else ""
