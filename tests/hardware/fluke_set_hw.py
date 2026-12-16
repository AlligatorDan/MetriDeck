"""The settings hardware test's logic as plain functions, so it runs in the normal suite (rulings R9-4..R9-8).

`tests/hardware/test_hw_fluke_set.py` is the bench run: it opens a real meter and drives one case per writable
setting. This module holds the session, the case, the neighbour picker and the verified restore, so
`tests/fluke/test_hw_fluke_set_logic.py` can drive the very same functions - including `open_session`, with an
injectable opener - against the in-process 199C simulator; the code the bench run executes is the code the
normal suite checks.

The verified restore (R9-5, R9-9, N1, I1), in order: the as-found file is validated with the driver's own
validator (`_read_setup_file` - the exact check `load_setup` makes: format, model, firmware, model identity
and SHA-256) BEFORE any IS or PS, and a bad file fails at once with no upload; then IS (a recording meter
fails naming the path, no upload); then the upload, retried ONCE and only on the driver's explicit PS refusal
(`FlukeRejected`: the meter answered the PS with a refusal acknowledge), after a fresh IS; then QS and a
node-by-node comparison against the saved block, ignoring the model's documented dependent nodes (81, 130,
140 on the 199C; 17 and 27 on the 123) and node 107 when the as-found timebase is 5 ms/div or slower. Any
other exception once the upload has started - timeout, serial I/O, malformed acknowledge, ProtocolError -
is never retried: the restore fails "restore outcome uncertain" with the as-found path and the original
error. Every failure raised here is chained to its cause; no exception escapes without the as-found path
in its message, and a non-`Exception` BaseException (KeyboardInterrupt, SystemExit) writes
"restore interrupted; as-found setup: <path>" to stderr before the original is re-raised unchanged.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from metrideck.errors import FlukeRejected
from metrideck.instruments.fluke import Fluke123
from metrideck.instruments.fluke.codec import parse_setup
from metrideck.instruments.fluke.profiles import PROFILE_190_II_2CH, PROFILE_199C
from metrideck.instruments.fluke.scopemeter import (
    FlukeScopeMeter, writable_choices, writable_names,
)
from metrideck.instruments.fluke.setup_map_123 import WRITABLE_123
from metrideck.instruments.fluke.setup_map_190 import DEPENDENT_NODES_190, WRITABLE_190
from metrideck.instruments.fluke.setup_map_199c import (
    DEPENDENT_NODES_199C, WRITABLE_199C, decode_settings,
)
from metrideck.instruments.fluke.writable import (
    SettingUnavailable, format_divs, parse_unit_value, parse_value,
)


class _Fluke199C(FlukeScopeMeter):
    """The 199C's open path: `open()` and `close()` as every other model's, with this model's profile."""

    PROFILE = PROFILE_199C
    MODEL = PROFILE_199C.display_name


class _Fluke190_2Ch(FlukeScopeMeter):
    """The 2-channel 190 Series II open path (`Fluke 190-202`)."""

    PROFILE = PROFILE_190_II_2CH
    MODEL = PROFILE_190_II_2CH.display_name


# model id: (meter class, the env var naming its bench port, its writable table, its dependent nodes)
MODELS = {
    "fluke199c": (_Fluke199C, "METRIDECK_HW_199C_PORT", WRITABLE_199C, DEPENDENT_NODES_199C),
    "fluke190-2ch": (_Fluke190_2Ch, "METRIDECK_HW_190_PORT", WRITABLE_190, DEPENDENT_NODES_190),
    "fluke123": (Fluke123, "METRIDECK_FLUKE_PORT", WRITABLE_123, frozenset({17, 27})),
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


@dataclass
class CaseState:
    """R9-7: whether the case has entered `set_settings`, so a `PS` could have landed. The flag is set
    immediately before the first write; a failure before it gets no recovery upload."""

    ps_landed: bool = False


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


def _saved_setup(session: Session) -> tuple[dict[int, bytes], set[int]]:
    """R9-9.1: the as-found file, validated with the driver's OWN validator (`_read_setup_file` - the
    exact check `load_setup` makes: format, model, firmware, model identity, SHA-256) before any IS or
    PS: its nodes, and the node ids the read-back comparison ignores (the model's dependent nodes, plus
    node 107 on a slow as-found timebase)."""
    raw = session.meter._read_setup_file(Path(session.as_found))
    saved_nodes = {node.id: node.data for node in parse_setup(raw)}
    ignore = set(MODELS[session.model_id][3])
    parsed = parse_unit_value(decode_settings(raw).get("Timebase", ""))
    if parsed is not None and parsed[1] == "s" and parsed[0] >= _SLOW_TIMEBASE_S:
        ignore.add(_NODE_107)                  # common.md: the meter adjusts node 107 at 5 ms/div and slower
    return saved_nodes, ignore


def _recording_or_fail(session: Session) -> None:
    """R9-5.2: the recording check, run immediately before every upload. A recording meter is never
    written to; a meter that cannot answer IS is a restore that cannot be confirmed. Both fail naming
    the as-found file."""
    try:
        recording = session.meter.status().recording
    except Exception as err:
        raise pytest.fail.Exception(
            f"the meter's status could not be read ({err}); whether the as-found setup at "
            f"{session.as_found} was restored cannot be confirmed - check the meter") from err
    if recording:
        raise pytest.fail.Exception(
            f"a TrendPlot started recording during the run: the as-found setup was NOT restored; "
            f"it is saved at {session.as_found} - restore it by hand, or with "
            f"`metrideck fluke setup load` once the meter is not recording")


def _restore(session: Session, saved_nodes: dict[int, bytes], ignore: set[int]) -> None:
    """R9-5.2..4: IS before every upload; the upload retried once and only on the driver's explicit PS
    refusal, after a fresh IS; QS and the node-by-node comparison. Any other exception once the upload
    has started is never retried and fails with the path and the original error. Every failure is
    chained to its cause (R9-9.2)."""
    path = session.as_found
    for attempt in (1, 2):
        _recording_or_fail(session)                  # R9-5.2/3: a fresh IS before EVERY upload
        try:
            session.meter.load_setup(path)
        except FlukeRejected as err:
            # R9-5.3: the driver's explicit PS refusal - the meter answered with a refusal
            # acknowledge. Retry once, and only after the fresh IS at the top of the loop.
            if attempt == 2:
                raise pytest.fail.Exception(
                    f"the meter refused the upload of the as-found setup at {path} ({err}); "
                    f"restore it by hand") from err
            continue
        break
    try:
        current_nodes = {node.id: node.data for node in parse_setup(session.meter.setup().raw)}
    except Exception as err:
        # R9-5.4: anything else once the upload has started - timeout, serial I/O, malformed
        # acknowledge, ProtocolError - is never retried, and the failure carries the path and the
        # original error.
        raise pytest.fail.Exception(
            f"restore outcome uncertain; as-found setup: {path}: {err}") from err
    changed = sorted(node_id for node_id in set(saved_nodes) | set(current_nodes)
                     if node_id not in ignore and saved_nodes.get(node_id) != current_nodes.get(node_id))
    if changed:
        raise pytest.fail.Exception(
            f"the meter did not read back the as-found setup at {path} (nodes {changed} differ)")


def restore(session: Session) -> None:
    """R9-5, R9-9: put the meter back to the setup saved as found, and prove it. The as-found file is
    validated with the driver's own validator FIRST, before any IS or PS (R9-9.1). Every failure names
    the as-found path and is chained to its cause (R9-9.2); one handler covers both the validation and
    the restore: a BaseException that is not an Exception (KeyboardInterrupt, SystemExit) writes the
    as-found path to stderr, then re-raises the original unchanged (R9-9.3)."""
    path = session.as_found
    try:
        try:
            saved_nodes, ignore = _saved_setup(session)
        except Exception as err:
            raise pytest.fail.Exception(
                f"cannot restore: as-found setup {path} unreadable: {err}") from err
        _restore(session, saved_nodes, ignore)
    except pytest.fail.Exception:
        raise                                        # already names the path and chains its cause
    except Exception as err:
        raise pytest.fail.Exception(
            f"restore outcome uncertain; as-found setup: {path}: {err}") from err
    except BaseException:
        sys.stderr.write(f"restore interrupted; as-found setup: {path}\n")
        raise                                        # R9-9.3: the original, unchanged


def open_session(model_id: str, backup_root: Path, *, open_meter=None) -> Session:
    """Open one model's meter and save its setup as found. Skips (with the meter's own words) when the
    port env var is unset, the writable table is empty, a TrendPlot is recording, or AUTO is on - the
    state in which the 199C refuses an edited setup. `open_meter` (R9-8) is an injectable opener taking
    no arguments and returning the open meter; the logic tests pass one that returns the in-process
    simulator, and the env var is not consulted when it is given."""
    meter_class, env_var, table, _ = MODELS[model_id]
    if open_meter is None:
        port = os.environ.get(env_var)
        if not port:
            pytest.skip(f"set {env_var} (for example COM6) to run this on the meter")
        open_meter = lambda: meter_class.open(port)      # noqa: E731 - the real bench open
    if not table:
        pytest.skip(f"{model_id} has no writable settings table yet")
    meter = open_meter()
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
    """R9-10: the driver's own validation and encoder path for the target, exactly as `set_settings` walks
    it before any `PS`. Only `SettingUnavailable` - the driver's own typed state refusal, raised at the
    three sites in writable.parse_value and setup_map_199c - skips; every other error here is a test
    failure, not a skip."""
    setting = MODELS[session.model_id][2][name]
    try:
        canonical = parse_value(setting, target, before)
    except SettingUnavailable as err:
        pytest.skip(str(err))
    except ValueError as err:
        pytest.fail(f"{name}: the driver refused the verified target {target!r} ({err}); that is not "
                    f"one of the three known state refusals")
    try:
        nodes = {node.id: node.data for node in session.meter.setup().nodes}
    except Exception as err:
        raise pytest.fail.Exception(
            f"{name}: the meter's present setup could not be read ({err}); the case cannot be checked") from err
    try:
        setting.encode(canonical, nodes)
    except SettingUnavailable as err:
        pytest.skip(str(err))
    except ValueError as err:
        pytest.fail(f"{name}: the driver refused the verified target {target!r} ({err}); that is not "
                    f"one of the three known state refusals")


def run_case(session: Session, name: str, state: CaseState | None = None) -> CaseResult:
    """One writable setting: write a neighbouring verified value, check the read-back, set the original
    back, and leave the meter's whole decoded settings as found (a dependent node moved is set back in one
    more write). Returns what it did; skips with the driver's own reason when the as-found state makes the
    setting unavailable; fails on anything else. `state` (R9-7) records that the first `set_settings` has
    been entered, so a `PS` could have landed."""
    state = state if state is not None else CaseState()
    if session.broken:
        pytest.skip(session.broken)
    meter = session.meter
    setting = MODELS[session.model_id][2][name]
    before = meter.settings()
    current = before.get(name)
    if current is None:
        pytest.fail(f"{name} is not among the meter's decoded settings: {sorted(before)}")
    choices = writable_choices(session.model_id, before).get(name, ())
    if not choices:
        if setting.probe_of is None:
            pytest.skip(f"{name} offers no verified value under the as-found state")
        # R9-10.3: the driver's own parser gives the reason - the current probe is not one of the
        # offered voltage probes - and only `SettingUnavailable` skips; any other ValueError fails.
        try:
            parse_value(setting, "", before)
        except SettingUnavailable as err:
            pytest.skip(str(err))
        except ValueError as err:
            pytest.fail(f"{name}: the driver's parser refused with {err!r}, which is not a state refusal")
        pytest.fail(f"{name} offers no verified value, but the driver's parser did not say why")
    target = neighbour(session.model_id, name, current, choices, before)
    _driver_precheck(session, name, target, before)

    state.ps_landed = True                     # R9-7: from here on, a PS may have landed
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
                 for other in session.baseline
                 if after.get(other) != session.baseline[other]
                 and not (session.model_id == "fluke190-2ch" and other == "AUTO"
                          and session.baseline.get("AUTO") == "on" and after.get("AUTO") == "off")}
    assert not differing, f"the meter's settings are not as found after {name}: {differing}"
    return CaseResult(setting=name, target=target, restored=current, put_back=put_back)


def run_case_guarded(session: Session, name: str) -> CaseResult:
    """N2, R9-7: `run_case`, but a failure that may have landed a `PS` is answered with the same verified
    restore the teardown runs, before the next case may write. A failure before the case entered
    `set_settings` gets no recovery upload - no PS could have landed - and a skip wrote nothing at all.
    If the recovery itself fails, the session is marked broken and every later case for this meter skips
    with where the as-found setup is."""
    if session.broken:
        pytest.skip(session.broken)
    state = CaseState()
    try:
        return run_case(session, name, state)
    except pytest.skip.Exception:
        raise                                   # a skip happens before any PS: the meter is as it was
    except BaseException as case_err:
        if not state.ps_landed:
            raise                               # R9-7: no PS could have landed: fail without any upload
        try:
            restore(session)
        except BaseException as recovery_err:
            # R9-8: the recovery failed - the case fails naming the as-found path, and the session is
            # marked broken so every later case for this meter skips with where the setup is.
            session.broken = (f"the meter was not restored after the {name} case; its as-found setup is "
                              f"saved at {session.as_found} - restore it by hand before running on")
            pytest.fail(f"the {name} case failed ({case_err}) and the recovery restore failed "
                        f"({recovery_err}); the as-found setup is saved at {session.as_found} - restore "
                        f"it by hand before running on")
        raise


def ps_count(meter: FlukeScopeMeter) -> int:
    """The `PS` commands the meter's simulator has received - the logic tests count them (R9-4). Only a
    simulated meter's port keeps a command log; a real meter has none and this returns -1."""
    port = getattr(getattr(meter, "_link", None), "_port", None)
    log = getattr(port, "log", None)
    if log is None:
        return -1
    return sum(1 for line in log if line.split(" ", 1)[0] == "PS")


def command_log(meter: FlukeScopeMeter) -> list[str]:
    """The simulator port's received-command log, for checking the order of IS, PS and ST (R9-5.3)."""
    port = getattr(getattr(meter, "_link", None), "_port", None)
    return list(getattr(port, "log", []))