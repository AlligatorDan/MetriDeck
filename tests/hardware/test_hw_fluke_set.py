"""Tests against the real Fluke ScopeMeters that change settings: one test per writable setting of each model
with a non-empty table. Each case reads the present value, sets a neighbouring verified value, checks the
read-back, sets the original back, and puts back anything a dependent node moved; the model's whole fixture
restores the setup saved as found at the start and verifies it, so the meter is left as it was.

The file is skipped unless a bench port env var names its port (per model: `FREESCOPE_HW_199C_PORT` for the
199C, `FREESCOPE_FLUKE_PORT` for the 123), and like every hardware test it is deselected by default. A model
whose port env var is unset or whose writable table is empty (today the 123, until its bench task fills it)
skips with its reason.

Bench: the meter's optical cable on that port, in scope mode with AUTO off (on the 199C, `PS` of an edited
setup is refused while AUTO is on), and no TrendPlot recording. Run with `-v -rs`: a skipped case means the
meter's as-found state made that setting unavailable (the driver's own reason is the skip reason - a trigger
level while the source is Ext, a `B` off while a reading uses B, a range whose probe is not a voltage ratio),
and every other refusal or mismatch is a failure.

    $env:FREESCOPE_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_fluke_set.py -v -rs

Per model, the fixture opens the meter, skips when a TrendPlot is recording or AUTO is on (with the meter's
own words), saves the setup as found to pytest's temp folder, and at teardown checks nothing is recording,
loads the saved setup back (retrying one refused upload once), reads it back and compares it node by node
with the saved block, ignoring the documented dependent nodes (81, 130, 140 on the 199C; 17 and 27 on the
123), and fails naming the as-found file when the restore cannot be confirmed. The meter closes in a
finally either way.

Per case: the present value, a neighbouring verified value (the next choice in the list, or current +/- one
grid step for the division fields, inside the R4-3 range), `set_settings` (its own backup under the temp
folder, `PS`, `QS` read-back), the read-back checked, the original set back, and the full decoded settings
compared with the as-found baseline - any other writable setting a dependent node moved is set back in one
`set_settings` call, then the decoded settings must equal the baseline.

Backups go to pytest's temp folder, never to the owner's captures folder. The settings traffic is the
guarded `IS`, `QS`, the `PS` of `set_settings` and the `PS` of `load_setup`, on top of the connection and
error-handling exchanges every session makes (identify and baud change on open and close, `ST` after a
refusal). It never sends CM, DS, RI, GL, GR, TA, SO, GD, RS, AT or a keypad command.
"""
import json
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

from freescope.errors import ProtocolError
from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.codec import parse_setup
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter, writable_choices, writable_names
from freescope.instruments.fluke.setup_map_123 import WRITABLE_123
from freescope.instruments.fluke.setup_map_199c import DEPENDENT_NODES_199C, WRITABLE_199C
from freescope.instruments.fluke.writable import format_divs

pytestmark = pytest.mark.hardware


class _Fluke199C(FlukeScopeMeter):
    """The 199C's open path: `open()` and `close()` as every other model's, with this model's profile."""

    PROFILE = PROFILE_199C
    MODEL = PROFILE_199C.display_name


_MODELS = {
    # model id: (meter class, the env var naming its bench port, its writable table, its dependent nodes)
    "fluke199c": (_Fluke199C, "FREESCOPE_HW_199C_PORT", WRITABLE_199C, DEPENDENT_NODES_199C),
    "fluke123": (Fluke123, "FREESCOPE_FLUKE_PORT", WRITABLE_123, frozenset({17, 27})),
}

if not any(os.environ.get(entry[1]) for entry in _MODELS.values()):
    pytest.skip("set FREESCOPE_HW_199C_PORT or FREESCOPE_FLUKE_PORT (for example COM6) to run the "
                "Fluke settings hardware test", allow_module_level=True)

_CASES = [(model_id, name) for model_id, entry in _MODELS.items() for name in entry[2]]


@dataclass(frozen=True)
class _Session:
    """One model's open meter for the whole module: the meter, its as-found setup file, a backup folder
    under pytest's temp folder, and the decoded settings as found."""

    meter: FlukeScopeMeter
    model_id: str
    as_found: Path
    backup_dir: Path
    baseline: dict[str, str]


def _restore(session: _Session) -> None:
    """R9-2: put the meter back to the setup saved as found, and prove it. Nothing is written while a
    TrendPlot records; a refused upload is retried once after re-checking that; the read-back is compared
    node by node with the saved block, ignoring the documented dependent nodes."""
    meter, model_id = session.meter, session.model_id
    if meter.status().recording:
        pytest.fail(f"a TrendPlot started recording during the run: the as-found setup was NOT restored; "
                    f"it is saved at {session.as_found} - restore it by hand, or with "
                    f"`freescope-cli fluke setup load` once the meter is not recording")
    ignore = _MODELS[model_id][3]
    saved_nodes = {node.id: node.data for node in parse_setup(session.as_found_bytes())}
    for attempt in (1, 2):
        try:
            meter.load_setup(session.as_found)
        except (ProtocolError, ValueError) as err:   # a refused upload or a file the meter will not take
            if attempt == 2 or meter.status().recording:
                pytest.fail(f"the as-found setup at {session.as_found} was not accepted ({err}); "
                            f"restore it by hand")
            continue
        current_nodes = {node.id: node.data for node in parse_setup(meter.setup().raw)}
        changed = sorted(node_id for node_id in set(saved_nodes) | set(current_nodes)
                         if node_id not in ignore and saved_nodes.get(node_id) != current_nodes.get(node_id))
        if not changed:
            return
        if attempt == 2:
            pytest.fail(f"the meter did not read back the as-found setup at {session.as_found} "
                        f"(nodes {changed} differ)")


def _as_found_bytes(session: _Session) -> bytes:
    """The setup block the as-found file saved, for the node-by-node comparison at teardown."""
    return bytes.fromhex(json.loads(session.as_found.read_text(encoding="utf-8"))["raw_hex"])


def _a_reading_uses_b(meter: FlukeScopeMeter) -> bool:
    """Whether reading 1 or 2 is on and takes input B (nodes 51 and 52: byte 0 bit 0x80 on, byte 1 0x02),
    the state in which the driver refuses `B` off - the same check the driver's own encoder makes."""
    nodes = {node.id: node.data for node in meter.setup().nodes}
    return any(len(data) >= 2 and (data[0] & 0x80) and data[1] == 0x02
               for data in (nodes.get(51), nodes.get(52)))


@pytest.fixture(scope="module")
def sessions(tmp_path_factory):
    """One open meter per model, opened on first use and restored and closed at the end of the module."""
    opened: dict[str, _Session] = {}

    def get(model_id: str) -> _Session:
        if model_id in opened:
            return opened[model_id]
        meter_class, env_var, table, _ = _MODELS[model_id]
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
            as_found = meter.save_setup(tmp_path_factory.mktemp(f"fluke-{model_id}") / "as-found")
            session = _Session(meter, model_id, as_found,
                               tmp_path_factory.mktemp(f"setup-backups-{model_id}"), meter.settings())
        except BaseException:
            meter.close()
            raise
        opened[model_id] = session
        return session

    yield get

    for session in opened.values():
        try:
            _restore(session)
        finally:
            session.meter.close()


def _divs(text: str) -> Decimal:
    """A division text as the driver's own parser reads it (`parse_value`'s grid branch)."""
    return Decimal(text.removesuffix(" div").strip())


def _neighbour(model_id: str, name: str, current: str, choices: tuple[str, ...]) -> str:
    """R9-3: a neighbouring verified value. A division field moves one grid step (its own step in the
    model's table) from the present value, staying inside its range; every other field takes the next
    choice in the list, or the previous one when the present value is last."""
    setting = _MODELS[model_id][2].get(name)
    if setting is not None and setting.grid is not None:
        low, high, step = setting.grid
        value = _divs(current)
        for candidate in (value + step, value - step):
            if low <= candidate <= high:
                return format_divs(candidate)
        pytest.fail(f"{name} has no neighbour inside {low}..{high} div from {current!r}")
    index = next((i for i, choice in enumerate(choices) if choice.lower() == current.lower()), None)
    if index is None:
        pytest.fail(f"{name}'s present value {current!r} is not one of its verified choices {choices!r}")
    if index == len(choices) - 1:
        return choices[index - 1]                  # the present value is last: its neighbour is the one before
    return choices[index + 1]


@pytest.mark.parametrize("model_id,setting", _CASES, ids=[f"{model_id}-{name}" for model_id, name in _CASES])
def test_hw_fluke_set_each_writable(sessions, model_id, setting):
    """One writable setting: write a neighbouring verified value, check the read-back, set the original
    back, and leave the meter's whole decoded settings as found (a dependent node moved is set back too)."""
    session = sessions.get(model_id)
    meter = session.meter

    before = meter.settings()
    current = before.get(setting)
    if current is None:
        pytest.fail(f"{setting} is not among the meter's decoded settings: {sorted(before)}")
    setting_def = _MODELS[model_id][2].get(setting)
    choices = writable_choices(model_id, before).get(setting, ())
    if setting_def is not None and setting_def.grid is not None:
        # A division field: its legal values are the grid, wider than the 0.5-div picks the form shows,
        # so an on-grid present value like "+0.04 div" is exercised, not skipped.
        low, high, _step = setting_def.grid
        try:
            value = _divs(current)
        except Exception:
            pytest.skip(f"{setting} is {current!r} as found, not a division value")
        if not low <= value <= high:
            pytest.skip(f"{setting} is {current!r} as found, outside its {low}..{high} div range")
    elif not choices:
        pytest.skip(f"{setting} offers no verified value under the as-found state")
    elif current.lower() not in {choice.lower() for choice in choices}:
        pytest.skip(f"{setting} is {current!r} as found, not one of its verified choices")

    target = _neighbour(model_id, setting, current, choices)

    # The two refusals the driver makes for the as-found state alone (199C-6): skip with the driver's own
    # words before the write. Any other ValueError is a bug, not a state limit, and fails the case.
    if setting == "Trigger level" and before.get("Trigger source") == "Ext":
        pytest.skip(f"{setting} is unavailable in the as-found state: Trigger level cannot be set while "
                    f"Trigger source is Ext")
    if setting == "B" and target == "off" and _a_reading_uses_b(meter):
        pytest.skip(f"{setting} is unavailable in the as-found state: a reading uses input B; move it to "
                    f"input A on the meter first")
    try:
        result = meter.set_settings({setting: target}, session.backup_dir)
    except ValueError:
        pytest.fail(f"{setting}: the driver refused the verified target {target!r}; that is not an "
                    f"as-found state limit")

    assert result.settings.get(setting) == target, (
        f"{setting} read back as {result.settings.get(setting)!r}, not {target!r} (backup: {result.backup})")

    restored = meter.set_settings({setting: current}, session.backup_dir)
    assert restored.settings.get(setting) == current, (
        f"{setting} did not read back as its original {current!r} (backup: {restored.backup})")

    after = meter.settings()
    moved = {name: session.baseline[name] for name in writable_names(model_id)
             if name != setting and name in after and name in session.baseline
             and after[name] != session.baseline[name]}
    if moved:
        # A dependent node moved (a timebase change clamps the trigger position): set those back to their
        # as-found values in one write, then the whole decoded settings must equal the baseline.
        put_back = meter.set_settings(moved, session.backup_dir)
        after = put_back.settings
    differing = {name: (after.get(name), session.baseline.get(name))
                 for name in session.baseline if after.get(name) != session.baseline[name]}
    assert not differing, f"the meter's settings are not as found after {setting}: {differing}"