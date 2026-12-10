"""The settings hardware test's logic as plain functions, so it runs in the normal suite (ruling R9-4).

`tests/hardware/test_hw_fluke_set.py` is the bench run: it opens a real meter and drives one case per writable
setting. This module holds the session, the case, the neighbour picker and the verified restore, so
`tests/fluke/test_hw_fluke_set_logic.py` can drive the very same functions against the in-process 199C
simulator - the code the bench run executes is the code the normal suite checks.

The verified restore (R9-2, N1): nothing is written while a TrendPlot records - the recording check runs
immediately before EVERY upload; a refused upload is retried once, after re-checking that; a read-back that
differs fails naming the as-found file and is never answered with a second upload. The read-back ignores the
model's documented dependent nodes (81, 130, 140 on the 199C; 17 and 27 on the 123) and node 107 when the
as-found timebase is 5 ms/div or slower, the one the meter adjusts there.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from freescope.errors import ProtocolError
from freescope.instruments.fluke import Fluke123, sim199c
from freescope.instruments.fluke.codec import parse_setup
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import (
    FlukeScopeMeter, writable_choices, writable_names,
)
from freescope.instruments.fluke.setup_map_123 import WRITABLE_123
from freescope.instruments.fluke.setup_map_199c import (
    DEPENDENT_NODES_199C, WRITABLE_199C, decode_settings,
)
from freescope.instruments.fluke.writable import format_divs, parse_unit_value, parse_value


class _Fluke199C(FlukeScopeMeter):
    """The 199C's open path: `open()` and `close()` as every other model's, with this model's profile."""

    PROFILE = PROFILE_199C
    MODEL = PROFILE_199C.display_name


# model id: (meter class, the env var naming its bench port, its writable table, its dependent nodes)
MODELS = {
    "fluke199c": (_Fluke199C, "FREESCOPE_HW_199C_PORT", WRITABLE_199C, DEPENDENT_NODES_199C),
    "fluke123": (Fluke123, "FREESCOPE_FLUKE_PORT", WRITABLE_123, frozenset({17, 27})),
}

_NODE_107 = 107                    # the node the meter adjusts at 5 ms/div and slower (common.md)
_SLOW_TIMEBASE_S = Decimal("0.005")


@dataclass
class Session:
    """One model's open meter for the whole run: the meter, its as-found setup file, a backup folder under
    pytest's temp folder, the decoded settings as found, and - once a failed case could not be recovered -
    the words every later case for this meter skips with."""

    meter: FlukeScopeMeter
    model_id: str
    as_found: Path
    backup_dir: Path
    baseline: dict[str, str]
    broken: str | None = field(default=None)


@dataclass(frozen=True)
class CaseResult:
    """What one case did: the setting, the neighbouring value written, the value set back, and whether a
    dependent node moved and was put back in one more write."""

    setting: str
    target: str
    restored: str
    put_back: bool


def saved_block(session: Session) -> bytes:
    """The setup block the as-found file saved (`save_setup`'s `raw_hex`), for the node-by-node comparison."""
    return bytes.fromhex(json.loads(session.as_found.read_text(encoding="utf-8"))["raw_hex"])


def _recording_or_fail(session: Session) -> None:
    """R9-2/N1: the recording check, run immediately before every upload and once before the read-back.
    A meter that cannot answer IS is a restore that cannot be confirmed: fail naming the as-found file."""
    try:
        recording = session.meter.status().recording
    except Exception as err:
        pytest.fail(f"the meter's status could not be read ({err}); whether the as-found setup at "
                    f"{session.as_found} was restored cannot be confirmed - check the meter")
    if recording:
        pytest.fail(f"a TrendPlot started recording during the run: the as-found setup was NOT restored; "
                    f"it is saved at {session.as_found} - restore it by hand, or with "
                    f"`freescope-cli fluke setup load` once the meter is not recording")


def _read_nodes_or_fail(session: Session) -> dict[int, bytes]:
    """The meter's present setup as nodes. A QS that cannot be answered is a restore that cannot be
    confirmed: fail naming the as-found file (I1)."""
    try:
        return {node.id: node.data for node in parse_setup(session.meter.setup().raw)}
    except Exception as err:
        pytest.fail(f"the meter's setup could not be read back ({err}); whether the as-found setup at "
                    f"{session.as_found} was restored cannot be confirmed - check the meter")


def _ignore_node_107(session: Session) -> bool:
    """common.md: node 107 is ignored in a read-back check on a timebase write, because the meter adjusts it
    at 5 ms/div and slower. The restore uploads the as-found block, so the exception applies when the
    as-found timebase is that slow or slower."""
    try:
        parsed = parse_unit_value(decode_settings(saved_block(session)).get("Timebase", ""))
    except Exception:
        return False
    return parsed is not None and parsed[1] == "s" and parsed[0] >= _SLOW_TIMEBASE_S


def restore(session: Session) -> None:
    """R9-2, N1, I1: put the meter back to the setup saved as found, and prove it. Nothing is written while
    a TrendPlot records - the check runs before every upload; a refused upload is retried once, after
    re-checking that; the read-back is compared node by node with the saved block, ignoring the documented
    dependent nodes, and a mismatch fails naming the as-found file - it is never answered with a second
    upload."""
    ignore = set(MODELS[session.model_id][3])
    if _ignore_node_107(session):
        ignore.add(_NODE_107)
    saved_nodes = {node.id: node.data for node in parse_setup(saved_block(session))}
    _recording_or_fail(session)
    for attempt in (1, 2):
        _recording_or_fail(session)                    # N1: immediately before EVERY upload
        try:
            session.meter.load_setup(session.as_found)
        except (ProtocolError, ValueError) as err:     # a refused upload or a file the meter will not take
            if attempt == 2:
                pytest.fail(f"the as-found setup at {session.as_found} was not accepted ({err}); "
                            f"restore it by hand")
            continue
        break
    current_nodes = _read_nodes_or_fail(session)
    changed = sorted(node_id for node_id in set(saved_nodes) | set(current_nodes)
                     if node_id not in ignore and saved_nodes.get(node_id) != current_nodes.get(node_id))
    if changed:
        pytest.fail(f"the meter did not read back the as-found setup at {session.as_found} "
                    f"(nodes {changed} differ)")


def open_session(model_id: str, backup_root: Path) -> Session:
    """Open one model's meter on its bench port and save its setup as found. Skips (with the meter's own
    words) when the port env var is unset, the writable table is empty, a TrendPlot is recording, or AUTO is
    on - the state in which the 199C refuses an edited setup."""
    meter_class, env_var, table, _ = MODELS[model_id]
    port = os.environ.get(env_var)
    if not port:
        pytest.skip(f"set {env_var} (for example COM6) to run this on the meter")
    if not table:
        pytest.skip(f"{model_id} has no writable settings table yet")
    meter = meter_class.open(port)
    try:
        if meter.status().recording:
            pytest.skip("a TrendPlot is recording on the meter: stop it on the meter, then rerun")
        blocker = meter.write_blocker()
        if blocker:
            pytest.skip(blocker)                # AUTO is on: turn it off on the meter, then rerun
        as_found = meter.save_setup(backup_root / "as-found")
        return Session(meter, model_id, as_found, backup_root / "setup-backups", meter.settings())
    except BaseException:
        meter.close()
        raise


def neighbour(model_id: str, name: str, current: str, choices: tuple[str, ...],
              settings: dict[str, str]) -> str:
    """R9-3, I2: a neighbouring verified value, and the present value itself, both checked with the driver's
    own `parse_value` before anything is sent. A division field moves one grid step (its own step in the
    model's table) from the present value, staying inside its range; every other field takes the next choice
    in the list, or the previous one when the present value is last. A present value the driver will not
    write (off grid, out of range) skips the case: it could not be set back, so the case writes nothing."""
    setting = MODELS[model_id][2].get(name)
    if setting is None:
        pytest.fail(f"{name} is not in {model_id}'s writable table")
    if setting.grid is not None:
        try:
            canonical = parse_value(setting, current, settings)
        except ValueError as err:
            pytest.skip(f"{name} is {current!r} as found, which the driver will not write ({err}); "
                        f"the case could not set it back, so it wrote nothing")
        low, high, step = setting.grid
        value = Decimal(canonical.removesuffix(" div").strip())
        for candidate in (value + step, value - step):
            if low <= candidate <= high:
                text = format_divs(candidate)
                try:
                    parse_value(setting, text, settings)      # I2: the neighbour is writable too
                except ValueError as err:
                    pytest.fail(f"{name}: the neighbour {text!r} of {current!r} is not writable ({err})")
                return text
        pytest.fail(f"{name} has no neighbour inside {low}..{high} div from {current!r}")
    index = next((i for i, choice in enumerate(choices) if choice.lower() == current.lower()), None)
    if index is None:
        pytest.fail(f"{name}'s present value {current!r} is not one of its verified choices {choices!r}")
    target = choices[index - 1] if index == len(choices) - 1 else choices[index + 1]
    try:
        parse_value(setting, target, settings)                # I2: the target is writable under this state
    except ValueError as err:
        pytest.fail(f"{name}: the verified target {target!r} is not writable ({err})")
    return target


def _driver_precheck(session: Session, name: str, target: str, before: dict[str, str]) -> None:
    """I3: the driver's own validation and encoder path for the target, exactly as `set_settings` walks it
    before any `PS` - no pre-guessing of state refusals here. A refusal for the as-found state (a trigger
    level while the source is Ext, a `B` off while a reading uses B, a range whose probe is not a voltage
    ratio) skips the case with the driver's exact message; anything else is a bug and fails."""
    setting = MODELS[session.model_id][2][name]
    try:
        canonical = parse_value(setting, target, before)
        setting.encode(canonical, {node.id: node.data for node in session.meter.setup().nodes})
    except ValueError as err:
        pytest.skip(f"{name} is unavailable in the as-found state: {err}")


def run_case(session: Session, name: str) -> CaseResult:
    """One writable setting: write a neighbouring verified value, check the read-back, set the original
    back, and leave the meter's whole decoded settings as found (a dependent node moved is set back in one
    more write). Returns what it did; skips with the driver's own reason when the as-found state makes the
    setting unavailable; fails on anything else."""
    if session.broken:
        pytest.skip(session.broken)
    meter = session.meter
    before = meter.settings()
    current = before.get(name)
    if current is None:
        pytest.fail(f"{name} is not among the meter's decoded settings: {sorted(before)}")
    choices = writable_choices(session.model_id, before).get(name, ())
    if not choices:
        pytest.skip(f"{name} offers no verified value under the as-found state")
    target = neighbour(session.model_id, name, current, choices, before)
    _driver_precheck(session, name, target, before)

    result = meter.set_settings({name: target}, session.backup_dir)
    assert result.settings.get(name) == target, (
        f"{name} read back as {result.settings.get(name)!r}, not {target!r} (backup: {result.backup})")

    restored = meter.set_settings({name: current}, session.backup_dir)
    assert restored.settings.get(name) == current, (
        f"{name} did not read back as its original {current!r} (backup: {restored.backup})")

    after = meter.settings()
    moved = {other: session.baseline[other] for other in writable_names(session.model_id)
             if other != name and other in after and other in session.baseline
             and after[other] != session.baseline[other]}
    put_back = False
    if moved:
        # A dependent node moved (a timebase change clamps the trigger position): set those back to their
        # as-found values in one write, then the whole decoded settings must equal the baseline.
        put_back = True
        after = meter.set_settings(moved, session.backup_dir).settings
    differing = {other: (after.get(other), session.baseline.get(other))
                 for other in session.baseline if after.get(other) != session.baseline[other]}
    assert not differing, f"the meter's settings are not as found after {name}: {differing}"
    return CaseResult(setting=name, target=target, restored=current, put_back=put_back)


def run_case_guarded(session: Session, name: str) -> CaseResult:
    """N2: `run_case`, but a failure that may have landed a `PS` is answered with the same verified restore
    the teardown runs, before the next case may write. A skip wrote nothing and needs no recovery. If the
    recovery itself fails, the session is marked broken and every later case for this meter skips with
    where the as-found setup is."""
    if session.broken:
        pytest.skip(session.broken)
    try:
        return run_case(session, name)
    except pytest.skip.Exception:
        raise                                   # a skip happens before any PS: the meter is as it was
    except BaseException:
        try:
            restore(session)
        except BaseException:
            session.broken = (f"the meter was not restored after the {name} case; its as-found setup is "
                              f"saved at {session.as_found} - restore it by hand before running on")
        raise


def ps_count(meter: FlukeScopeMeter) -> int:
    """The `PS` commands the meter's simulator has received - the logic tests count them (R9-4). Only a
    simulated meter's port keeps a command log; a real meter has none and this returns -1."""
    port = getattr(getattr(meter, "_link", None), "_port", None)
    log = getattr(port, "log", None)
    if log is None:
        return -1
    return sum(1 for line in log if line.split(" ", 1)[0] == "PS")