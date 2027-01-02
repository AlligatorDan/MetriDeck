"""Tests for cross-instrument correlation TriggerRule, LogDefinition validation, writer bookmarks, and LogRunner."""
from __future__ import annotations

import contextlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from metrideck.datalog import (
    CsvLogWriter,
    LogDefinition,
    LogRunner,
    ReadingRef,
    TriggerRule,
    Waveform,
    header_units,
)
from metrideck.datalog import definition as definition_module
from metrideck.instruments.models import MODELS, ModelDescription

from .test_runner import _VirtualStop

STARTED = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
REF_MAIN = ReadingRef("fluke123", "A.main")
REF_HZ = ReadingRef("hantek", "ch1.freq")
REF_LCR = ReadingRef("openlcr", "secondary")


class StepClock:
    """Deterministic clock for fast runner tests without sleeping."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt

    def pc(self) -> datetime:
        return STARTED + timedelta(seconds=self.t)


def finished(runner: LogRunner, clock: StepClock) -> str:
    """Why the log ended. The pauses between its rows pass on `clock`: nothing really waits."""
    runner.stop_event = _VirtualStop(clock)
    return runner.run()


class ScriptedSource:
    """Minimal scripted Source for testing correlation and capture_sources."""

    def __init__(self, id: str, *, model: str = "fluke123",  # noqa: A002
                 series: dict[str, list[float | None]] | None = None,
                 units: dict[str, str | None] | None = None,
                 capturable: bool = True):
        self.id = id
        self.model = model
        self._series = dict(series or {})
        self._units = dict(units or {})
        self._capturable = capturable
        self.holds = 0
        self.read_index = 0
        self.capture_calls: list[tuple[int, int]] = []  # (call_index, holds_open_during_capture)
        self.read_calls = 0

    def identity(self) -> str:
        return f"{self.id}-idn"

    def units(self, readings: list[str]) -> dict[str, str | None]:
        return {name: self._units.get(name) for name in readings}

    @contextlib.contextmanager
    def hold(self, wait_s: float | None):
        self.holds += 1
        try:
            yield
        finally:
            self.holds -= 1

    def snapshot(self) -> dict[str, str]:
        return {"mode": "auto"}

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        idx = self.read_index
        self.read_index += 1
        self.read_calls += 1
        out: dict[str, tuple[float | None, str | None]] = {}
        for name in readings:
            seq = self._series.get(name, [])
            val = seq[idx] if idx < len(seq) else None
            out[name] = (val, None if val is not None else "no reading")
        return out

    def capture(self) -> tuple[str, dict[str, str]]:
        if not self._capturable:
            raise RuntimeError("not capturable")
        idx = len(self.capture_calls)
        self.capture_calls.append((idx, self.holds))
        return f"cap-{self.id}-{idx}", {"scale": "1.0"}


# ---- TriggerRule validation, matching, parsing, JSON -------------------------------------------------------

def test_trigger_rule_matches_and_describe():
    lt_rule = TriggerRule(REF_MAIN, "lt", 3.1, label="rail sag")
    assert lt_rule.matches(3.09) is True
    assert lt_rule.matches(3.1) is False
    assert lt_rule.matches(3.2) is False
    assert lt_rule.matches(None) is False
    assert lt_rule.matches(math.nan) is False
    assert lt_rule.matches(math.inf) is False
    assert lt_rule.matches(-math.inf) is False
    assert lt_rule.matches(True) is False  # type: ignore[arg-type]
    assert lt_rule.describe() == "fluke123:A.main < 3.1"

    gt_rule = TriggerRule(REF_LCR, "gt", 1.0)
    assert gt_rule.matches(1.1) is True
    assert gt_rule.matches(1.0) is False
    assert gt_rule.describe() == "openlcr:secondary > 1"

    out_rule = TriggerRule(REF_MAIN, "outside", 3.1, threshold_high=3.5)
    assert out_rule.matches(3.09) is True
    assert out_rule.matches(3.51) is True
    assert out_rule.matches(3.1) is False
    assert out_rule.matches(3.3) is False
    assert out_rule.matches(3.5) is False
    assert out_rule.matches(None) is False
    assert out_rule.describe() == "fluke123:A.main outside 3.1..3.5"


@pytest.mark.parametrize("kwargs", [
    {"reading": "fluke123:A.main"},
    {"op": "eq"},
    {"threshold": math.nan},
    {"threshold": math.inf},
    {"threshold": "3.1"},
    {"threshold": True},
    {"threshold_high": 5.0},                         # must be None when op != "outside"
    {"op": "outside", "threshold_high": None},       # required when op == "outside"
    {"op": "outside", "threshold": 3.5, "threshold_high": 3.5},
    {"op": "outside", "threshold": 3.5, "threshold_high": 3.1},
    {"op": "outside", "threshold_high": math.nan},
    {"action": "notify"},
    {"capture_instrument": ""},
    {"cooldown_rows": -1},
    {"cooldown_rows": 1.5},
    {"cooldown_rows": True},
    {"label": 123},
])
def test_trigger_rule_validation_rejects_invalid(kwargs):
    base = dict(reading=REF_MAIN, op="lt", threshold=3.1)
    with pytest.raises(ValueError):
        TriggerRule(**{**base, **kwargs})


def test_trigger_rule_parse_expressions():
    r1 = TriggerRule.parse("fluke123:A.main<3.1")
    assert r1 == TriggerRule(REF_MAIN, "lt", 3.1, action="both")

    r2 = TriggerRule.parse("openlcr:secondary > 1.0:bookmark")
    assert r2 == TriggerRule(REF_LCR, "gt", 1.0, action="bookmark")

    r3 = TriggerRule.parse("fluke123:A.main outside 3.1..3.5:capture")
    assert r3 == TriggerRule(REF_MAIN, "outside", 3.1, threshold_high=3.5, action="capture")

    r4 = TriggerRule.parse("fluke123:A.main < -1.5e-2")
    assert r4 == TriggerRule(REF_MAIN, "lt", -0.015, action="both")

    r5 = TriggerRule.parse("fluke123:A.main outside -2.0 .. 2.0")
    assert r5 == TriggerRule(REF_MAIN, "outside", -2.0, threshold_high=2.0, action="both")


@pytest.mark.parametrize("expr", [
    "",
    "not_a_rule",
    "fluke123:A.main==3.1",
    "badref<3.1",
    "fluke123:A.main<3.1:invalid_action",
    "fluke123:A.main outside 3.5..3.1",
    "fluke123:A.main<nan",
])
def test_trigger_rule_parse_rejects_invalid(expr):
    with pytest.raises(ValueError):
        TriggerRule.parse(expr)


def test_is_for_named_values_on_the_command_line():
    rule = TriggerRule.parse("fixture:lid is open:bookmark")
    assert (str(rule.reading), rule.op, rule.value, rule.action) == ("fixture:lid", "is", "open", "bookmark")
    assert rule.describe() == "fixture:lid is open" and TriggerRule.from_json(rule.to_json()) == rule
    assert not rule.matches(1.0)                                    # not before its place in the file is known
    assert rule.threshold is None


@pytest.mark.parametrize("expr, value, action, target", [
    ("fixture:lid is open", "open", "both", None), ("fixture:lid   is   half open->capture:hantek", "half open", "capture", "hantek"),
    ("fixture:mode is a<5", "a<5", "both", None), ("fixture:mode is this is it:both", "this is it", "both", None),
    ("fixture:mode is outside 1..2", "outside 1..2", "both", None)])
def test_a_name_may_contain_whatever_it_likes(expr, value, action, target):
    rule = TriggerRule.parse(expr)
    assert (rule.op, rule.value, rule.action, rule.capture_instrument) == ("is", value, action, target)
    assert str(rule.reading) in ("fixture:lid", "fixture:mode")


@pytest.mark.parametrize("kwargs", [
    {"value": None}, {"value": ""}, {"value": "  "}, {"value": 1}, {"threshold": 1.5}, {"threshold": -1}, {"threshold": True},
    {"threshold_high": 2.0}, {"op": "gt"}, {"op": "gt", "threshold": 1.0}, {"op": "gt", "value": None}])
def test_what_an_is_needs_and_the_others_do_not_have(kwargs):
    with pytest.raises(ValueError):
        TriggerRule(**{**dict(reading=ReadingRef("fixture", "lid"), op="is", value="open"), **kwargs})


def test_the_places_of_its_names_come_from_the_board():
    lid, fan = ReadingRef("fixture", "lid"), ReadingRef("fixture", "fan")
    rules = tuple(map(TriggerRule.parse, ("fixture:lid is open:bookmark", "fixture:fan < 50:both:hantek")))
    d = LogDefinition(name="Lid", readings=(lid, fan), interval_s=1.0, triggers=rules)
    known = d.with_places({lid: {"closed": 0, "open": 1}, fan: {}})
    assert [r.threshold for r in known.triggers] == [1.0, 50.0] and known.triggers[1] == rules[1]
    assert [known.triggers[0].matches(v) for v in (1.0, 0.0, None)] == [True, False, False]
    assert known.triggers[0].describe() == "fixture:lid is open"
    assert LogDefinition.from_json(known.to_json()) == known        # the sidecar has it, too
    again = known.with_places({lid: {"open": 0, "closed": 1}, fan: {}})
    assert again.triggers[0].threshold == 0.0                       # what a preset says about it does not count
    assert (known.name, known.readings, known.interval_s) == (d.name, d.readings, d.interval_s)


def test_a_name_is_found_however_it_is_written():
    lid = ReadingRef("fixture", "lid")
    d = LogDefinition(name="Lid", readings=(lid,), interval_s=1.0, triggers=(TriggerRule.parse("fixture:lid is OPEN"),))
    [rule] = d.with_places({lid: {"closed": 0, "open": 1}}).triggers
    assert (rule.value, rule.threshold) == ("open", 1.0)


@pytest.mark.parametrize("trigger, why", [
    ("fixture:lid is ajar", "^fixture:lid is ajar: it can be closed or open$"),
    ("fixture:lid>0.5", '^fixture:lid > 0.5: its values have names: use "is" .closed, open.$'),
    ("fixture:lid outside 0..0.5", '^fixture:lid outside 0..0.5: its values have names: use "is"'),
    ("fixture:fan is 50", "^fixture:fan is 50: its values are numbers: use >, < or outside$"),
    ("fluke123:A.main is 50", "^fluke123:A.main is 50: its values are numbers: use >, < or outside$")])
def test_what_does_not_go_together(trigger, why):
    refs = (ReadingRef("fixture", "lid"), ReadingRef("fixture", "fan"), REF_MAIN)
    d = LogDefinition(name="Lid", readings=refs, interval_s=1.0, triggers=(TriggerRule.parse(trigger),))
    with pytest.raises(ValueError, match=why):
        d.with_places({refs[0]: {"closed": 0, "open": 1}, refs[1]: {}})


def test_a_preset_with_names_and_one_from_before(tmp_path):
    d = LogDefinition(name="Lid", readings=(ReadingRef("fixture", "lid"), REF_MAIN), interval_s=1.0, triggers=(
        TriggerRule.parse("fixture:lid is half open:bookmark"), TriggerRule(REF_MAIN, "lt", 3.1)))
    d.save_preset(tmp_path / "lid.json")
    assert LogDefinition.load_preset(tmp_path / "lid.json") == d
    assert "value" not in d.to_json()["triggers"][1]                # as MetriDeck 0.4 has written it, and reads it


def test_trigger_rule_json_roundtrip():
    rule = TriggerRule(
        reading=REF_MAIN,
        op="outside",
        threshold=3.1,
        threshold_high=3.5,
        action="both",
        capture_instrument="hantek",
        cooldown_rows=2,
        label="rail out of spec",
    )
    assert TriggerRule.from_json(rule.to_json()) == rule


# ---- LogDefinition triggers validation & backward compatibility --------------------------------------------

def test_definition_backward_compat_without_triggers(tmp_path):
    d = LogDefinition(name="Plain", readings=(REF_MAIN,), interval_s=1.0)
    assert d.triggers == ()
    payload = d.to_json()
    assert "triggers" not in payload
    assert LogDefinition.from_json(payload) == d


def test_definition_preset_roundtrip_with_triggers(tmp_path):
    rules = (
        TriggerRule(REF_MAIN, "lt", 3.1, action="both", capture_instrument="hantek", cooldown_rows=1, label="sag"),
        TriggerRule(REF_MAIN, "gt", 3.6, action="bookmark", label="overshoot"),
    )
    d = LogDefinition(name="Triggered", readings=(REF_MAIN,), interval_s=1.0, max_rows=10, triggers=rules)
    data = d.to_json()
    assert "triggers" in data
    assert LogDefinition.from_json(data) == d
    preset = tmp_path / "triggered.preset.json"
    d.save_preset(preset)
    assert LogDefinition.load_preset(preset) == d


def test_definition_rejects_trigger_for_unlogged_reading():
    rule = TriggerRule(REF_HZ, "gt", 1000.0)
    with pytest.raises(ValueError, match="logged readings"):
        LogDefinition(name="Bad", readings=(REF_MAIN,), interval_s=1.0, triggers=(rule,))


def test_validate_rejects_scalar_only_capture_instrument(monkeypatch):
    scalar_model = ModelDescription(
        id="scalar_lcr", display_name="Scalar LCR", connection="serial",
        channels=("A",), captures=frozenset(), readings=("secondary",),
        actions=frozenset({"log"}), has_generator=False, decodable_setup=False, addable=False,
    )
    patched = dict(MODELS)
    patched["scalar_lcr"] = scalar_model
    monkeypatch.setattr(definition_module, "MODELS", patched)

    rule = TriggerRule(REF_MAIN, "lt", 3.1, action="capture", capture_instrument="lcr1")
    d = LogDefinition(name="Watch", readings=(REF_MAIN,), interval_s=1.0, triggers=(rule,))
    # Validated when models map resolves "lcr1" -> "scalar_lcr"
    with pytest.raises(ValueError, match="cannot capture waveforms"):
        definition_module.validate(d, models={"fluke123": "fluke123", "lcr1": "scalar_lcr"})
    # Valid when target is a scope model
    definition_module.validate(
        LogDefinition(name="Watch", readings=(REF_MAIN,), interval_s=1.0,
                      triggers=(TriggerRule(REF_MAIN, "lt", 3.1, action="capture", capture_instrument="hantek"),)),
        models={"fluke123": "fluke123", "hantek": "dso2d15"},
    )


# ---- Writer bookmark events & backward-compatible counts ---------------------------------------------------

def test_writer_bookmark_counts_only_added_when_present(tmp_path):
    d = LogDefinition(name="Bookmarks", readings=(REF_MAIN,), interval_s=1.0)
    src = ScriptedSource("fluke123")
    w = CsvLogWriter(tmp_path, d, {"fluke123": src}, started=STARTED, units=header_units(d, {"fluke123": src}))
    w.commit_row(STARTED, 0.0, {REF_MAIN: 3.3})
    w.write_sidecar(force=True)
    meta_before = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert set(meta_before["counts"]) == {"errors", "settings_changes", "delays", "waveforms"}

    w.stage("bookmark", {"row": 1, "reading": "fluke123:A.main", "value": 2.9,
                         "rule": "fluke123:A.main < 3.1", "label": "sag", "action": "bookmark"})
    w.commit_row(STARTED + timedelta(seconds=1), 1.0, {REF_MAIN: 2.9})
    w.close("rows")
    meta_after = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert meta_after["counts"]["bookmarks"] == 1
    assert len(meta_after["recent"]["bookmark"]) == 1
    journal = [json.loads(line) for line in w.journal_path.read_text(encoding="utf-8").splitlines()]
    assert journal == [{"kind": "bookmark", "row": 1, "reading": "fluke123:A.main", "value": 2.9,
                        "rule": "fluke123:A.main < 3.1", "label": "sag", "action": "bookmark"}]


# ---- LogRunner correlation, cooldowns, capture_sources, and deduplication ----------------------------------

def test_runner_bookmark_only_vs_capture_only_vs_both(tmp_path):
    # 1. bookmark-only
    meter = ScriptedSource("fluke123", series={"A.main": [3.3, 2.9, 3.3]})
    d_bm = LogDefinition(
        name="BookmarkOnly",
        readings=(REF_MAIN,),
        interval_s=0.2,
        max_rows=3,
        triggers=(TriggerRule(REF_MAIN, "lt", 3.1, action="bookmark", label="sag"),),
    )
    saved_bm = []
    clock = StepClock()
    notices: list[tuple[str, dict]] = []
    row_events: list[list[tuple[str, dict]]] = []
    w_bm = CsvLogWriter(tmp_path / "bm", d_bm, {"fluke123": meter}, started=STARTED,
                        units=header_units(d_bm, {"fluke123": meter}))
    runner_bm = LogRunner(
        d_bm, {"fluke123": meter}, w_bm,
        save_capture=lambda c, s, i, r: saved_bm.append((i, r)) or Path(f"{i}-{r}.npz"),
        clock=clock.now, now=clock.pc,
        on_row=lambda row: row_events.append(row["events"]),
        on_notice=lambda k, e: notices.append((k, e)),
    )
    assert finished(runner_bm, clock) == "rows"
    assert saved_bm == []
    assert row_events == [[], [("bookmark", {"row": 1, "reading": "fluke123:A.main", "value": 2.9,
                                             "rule": "fluke123:A.main < 3.1", "label": "sag", "action": "bookmark"})], []]
    meta_bm = json.loads(w_bm.sidecar_path.read_text(encoding="utf-8"))
    assert meta_bm["counts"]["bookmarks"] == 1
    assert meta_bm["counts"]["waveforms"] == 0

    # 2. capture-only (meter-only log triggering hantek via capture_sources!)
    meter2 = ScriptedSource("fluke123", series={"A.main": [3.3, 2.8, 3.4]})
    hantek = ScriptedSource("hantek", model="dso2d15")
    d_cap = LogDefinition(
        name="CaptureOnly",
        readings=(REF_MAIN,),
        interval_s=0.2,
        max_rows=3,
        triggers=(TriggerRule(REF_MAIN, "lt", 3.1, action="capture", label="sag"),),
    )
    saved_cap = []

    def saver_with_trigger(capture, settings, instrument, row, *, trigger=None):
        assert hantek.holds == 0 and meter2.holds == 0  # saved outside every hold
        saved_cap.append((instrument, row, trigger))
        return Waveform(tmp_path / "cap" / f"{instrument}-{row}.npz")

    w_cap = CsvLogWriter(tmp_path / "cap", d_cap, {"fluke123": meter2}, started=STARTED,
                         units=header_units(d_cap, {"fluke123": meter2}))
    runner_cap = LogRunner(
        d_cap, {"fluke123": meter2}, w_cap,
        capture_sources={"hantek": hantek},
        save_capture=saver_with_trigger,
        clock=clock.now, now=clock.pc,
    )
    assert finished(runner_cap, clock) == "rows"
    assert len(saved_cap) == 1
    assert saved_cap[0][0] == "hantek" and saved_cap[0][1] == 1
    assert saved_cap[0][2]["label"] == "sag"
    assert hantek.capture_calls == [(0, 1)]  # capture() executed under hantek hold
    assert hantek.read_calls == 0            # hantek was not logged in CSV columns
    meta_cap = json.loads(w_cap.sidecar_path.read_text(encoding="utf-8"))
    assert "bookmarks" not in meta_cap["counts"]
    assert meta_cap["counts"]["waveforms"] == 1
    events_cap = [json.loads(line) for line in w_cap.journal_path.read_text(encoding="utf-8").splitlines()]
    assert [e["kind"] for e in events_cap] == ["waveform"]
    assert events_cap[0]["trigger"]["rule"] == "fluke123:A.main < 3.1"

    # 3. both
    meter3 = ScriptedSource("fluke123", series={"A.main": [3.3, 2.7]})
    hantek3 = ScriptedSource("hantek", model="dso2d15")
    d_both = LogDefinition(
        name="Both",
        readings=(REF_MAIN,),
        interval_s=0.2,
        max_rows=2,
        triggers=(TriggerRule(REF_MAIN, "lt", 3.1, action="both", label="sag"),),
    )
    w_both = CsvLogWriter(tmp_path / "both", d_both, {"fluke123": meter3}, started=STARTED,
                          units=header_units(d_both, {"fluke123": meter3}))
    runner_both = LogRunner(
        d_both, {"fluke123": meter3}, w_both,
        capture_sources={"hantek": hantek3},
        save_capture=lambda c, s, i, r: tmp_path / "both" / f"{i}-{r}.npz",
        clock=clock.now, now=clock.pc,
    )
    assert finished(runner_both, clock) == "rows"
    events_both = [json.loads(line) for line in w_both.journal_path.read_text(encoding="utf-8").splitlines()]
    assert [e["kind"] for e in events_both] == ["bookmark", "waveform"]
    assert events_both[0]["triggered_capture"] == "hantek"
    assert events_both[1]["instrument"] == "hantek"
    assert events_both[1]["trigger"]["label"] == "sag"


def test_runner_cooldown_and_none_nan_safety(tmp_path):
    # Values: row 0=2.5 (fires), row 1=2.5 (cooldown), row 2=2.5 (cooldown), row 3=None (no), row 4=NaN (no), row 5=2.5 (fires!)
    meter = ScriptedSource("fluke123", series={"A.main": [2.5, 2.5, 2.5, None, math.nan, 2.5]})
    hantek = ScriptedSource("hantek", model="dso2d15")
    d = LogDefinition(
        name="Cooldown",
        readings=(REF_MAIN,),
        interval_s=0.2,
        max_rows=6,
        triggers=(TriggerRule(REF_MAIN, "lt", 3.0, action="both", cooldown_rows=2, label="low"),),
    )
    clock = StepClock()
    w = CsvLogWriter(tmp_path, d, {"fluke123": meter}, started=STARTED, units=header_units(d, {"fluke123": meter}))
    saved_rows = []
    runner = LogRunner(
        d, {"fluke123": meter}, w,
        capture_sources={"hantek": hantek},
        save_capture=lambda c, s, i, r: saved_rows.append(r) or tmp_path / f"{i}-{r}.npz",
        clock=clock.now, now=clock.pc,
    )
    assert finished(runner, clock) == "rows"
    assert saved_rows == [0, 5]
    events = [json.loads(line) for line in w.journal_path.read_text(encoding="utf-8").splitlines()]
    bookmarks = [e for e in events if e["kind"] == "bookmark"]
    assert [b["row"] for b in bookmarks] == [0, 5]


def test_an_is_fires_when_the_value_appears(tmp_path):
    """And not again as long as it stays, with or without empty cells in between."""
    lid = ReadingRef("fixture", "lid")
    values = [1.0, 1.0, 0.0, 1.0, None, 1.0, 0.0, 0.0, 1.0]
    d = LogDefinition(name="Lid", readings=(lid,), interval_s=0.2, max_rows=len(values), triggers=(
        TriggerRule.parse("fixture:lid is open:bookmark"),)).with_places({lid: {"closed": 0, "open": 1}})
    source, clock, marks = ScriptedSource("fixture", series={"lid": values}), StepClock(), []
    writer = CsvLogWriter(tmp_path, d, {"fixture": source}, started=STARTED)
    runner = LogRunner(d, {"fixture": source}, writer, clock=clock.now, now=clock.pc,
                       on_notice=lambda kind, event: marks.append(event["row"]) if kind == "bookmark" else None)
    assert finished(runner, clock) == "rows" and marks == [0, 3, 8]


def test_runner_deduplicates_multiple_firing_rules_and_periodic_waveform(tmp_path):
    meter = ScriptedSource("fluke123", series={"A.main": [2.5, 3.8]})
    hantek = ScriptedSource("hantek", model="dso2d15", series={"ch1.freq": [1000.0, 1000.0]})
    rules = (
        TriggerRule(REF_MAIN, "lt", 3.0, action="both", label="low"),
        TriggerRule(REF_MAIN, "outside", 3.0, threshold_high=3.5, action="both", label="out"),
    )
    # Row 0: rule 0 fires (2.5 < 3.0) AND rule 1 fires (2.5 outside 3.0..3.5), plus waveform_every=2 captures on row 1
    # Wait: test both rules firing on row 0, and on row 1 rule 1 + waveform_every=2 both target hantek!
    d = LogDefinition(
        name="Dedup",
        readings=(REF_HZ, REF_MAIN),
        interval_s=0.2,
        max_rows=2,
        waveform_every=2,
        triggers=rules,
    )
    clock = StepClock()
    sources = {"hantek": hantek, "fluke123": meter}
    w = CsvLogWriter(tmp_path, d, sources, started=STARTED, units=header_units(d, sources))
    captures = []
    runner = LogRunner(
        d, sources, w,
        save_capture=lambda c, s, i, r: captures.append((i, r)) or tmp_path / f"{i}-{r}.npz",
        clock=clock.now, now=clock.pc,
    )
    assert finished(runner, clock) == "rows"
    # Row 0: both rules fire -> 2 bookmarks, but only 1 capture on hantek
    # Row 1: rule 1 fires + waveform_every=2 -> 1 bookmark, and only 1 capture on hantek
    assert captures == [("hantek", 0), ("hantek", 1)]
    events = [json.loads(line) for line in w.journal_path.read_text(encoding="utf-8").splitlines()]
    bookmarks = [e for e in events if e["kind"] == "bookmark"]
    waveforms = [e for e in events if e["kind"] == "waveform"]
    assert len(bookmarks) == 3
    assert len(waveforms) == 2
    assert waveforms[0]["trigger"]["rules"] == ["fluke123:A.main < 3", "fluke123:A.main outside 3..3.5"]
    assert waveforms[1]["trigger"]["label"] == "out"


def test_runner_backward_compat_without_triggers(tmp_path):
    hantek = ScriptedSource("hantek", model="dso2d15", series={"ch1.freq": [1000.0, 1000.0]})
    d = LogDefinition(name="Legacy", readings=(REF_HZ,), interval_s=0.2, max_rows=2, waveform_every=1)
    clock = StepClock()
    w = CsvLogWriter(tmp_path, d, {"hantek": hantek}, started=STARTED, units=header_units(d, {"hantek": hantek}))
    runner = LogRunner(
        d, {"hantek": hantek}, w,
        save_capture=lambda c, s, i, r: tmp_path / f"{i}-{r}.npz",
        clock=clock.now, now=clock.pc,
    )
    assert finished(runner, clock) == "rows"
    meta = json.loads(w.sidecar_path.read_text(encoding="utf-8"))
    assert meta["counts"] == {"errors": 0, "settings_changes": 0, "delays": 0, "waveforms": 2}
    events = [json.loads(line) for line in w.journal_path.read_text(encoding="utf-8").splitlines()]
    assert all("trigger" not in e for e in events if e["kind"] == "waveform")
