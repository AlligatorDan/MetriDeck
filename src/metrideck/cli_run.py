"""`metrideck run`: a test plan on the bench, or on simulators."""
from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import click

from .cli_fluke import CliError, _exit_codes

if TYPE_CHECKING:
    from .runner.check import CheckedPlan, CheckedStep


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


@click.command()
@click.argument("plan", type=click.Path(exists=True, dir_okay=False))
@click.option("--check", "only_check", is_flag=True, help="Only look for mistakes. No instrument is opened or switched.")
@click.option("--bind", "bindings", multiple=True, metavar="ROLE=INSTRUMENT", callback=_bindings,
              help="Which instrument plays a role (default: the one with the role's name). Can be given more than once.")
@click.option("--bench", type=click.Path(exists=True, dir_okay=False), help="A file with such bindings; --bind goes first.")
@click.option("--fake", is_flag=True, help="Simulated instruments. A role without an instrument gets one that suits it.")
@click.pass_context
def run(ctx: click.Context, plan: str, only_check: bool, bindings: dict[str, str], bench: str | None, fake: bool) -> None:
    """Check a test plan: a YAML file with the steps of a board test.

    Everything that is wrong with it is listed with its line, and the exit code is 2. (Carrying a plan out is not built yet:
    for now there is only --check.)
    """
    from .runner.bind import load_bench
    from .runner.check import check_plan, problems_as_json
    from .runner.fields import PlanError
    from .runner.plan import load_plan

    as_json, fake = bool(ctx.obj["json"]), bool(fake or ctx.obj.get("fake"))
    if not only_check:
        raise click.UsageError("a plan can only be checked so far: add --check", ctx)
    with _exit_codes(ctx):
        try:
            loaded = load_plan(plan)
            if unknown := [role for role in bindings if role not in loaded.roles]:
                raise CliError(f"--bind: the plan has no role {unknown[0]!r} (it has: {', '.join(loaded.roles) or 'none'})")
            checked = check_plan(loaded, {**(load_bench(bench) if bench else {}), **bindings}, fake=fake,
                                 can_answer=sys.stdin.isatty() and not as_json)
        except PlanError as exc:
            if as_json:
                click.echo(json.dumps(problems_as_json(exc), indent=2))
            else:
                click.echo("\n".join(f"error: {line}" for line in str(exc).splitlines()), err=True)
            ctx.exit(2)
        click.echo(json.dumps({"ok": True, **checked.to_json()}, indent=2) if as_json else "\n".join(_shown(checked)))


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
