# Math Channels Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the A − B toggle with up to four menu-built math channels (M1–M4) that behave like
ordinary channels in every waveform view, the Library sidecar, Analyse and the Excel report.

**Architecture:** A Qt-free engine (`desk/math_channels.py`) owns definitions, units, names and evaluation;
the Library stores definitions (never results) in the sidecar; `WaveformView` draws math through a new
`desk/math_bar.py` chip bar and editor; device pages keep a per-device setup in `DeskConfig`; Analyse and
the report ask the engine for math traces.

**Tech Stack:** Python 3.10, numpy, PySide6 6.11, pyqtgraph, xlsxwriter, pytest + pytest-qt.

**Spec:** `docs/superpowers/specs/2026-12-07-math-channels-design.md` (approved 2026-12-07).

## Global Constraints

- Repo `C:\Users\Patri\OneDrive\Documents\Scope Desk Public Snapshot`, branch `feat/math-channels`. Never push.
  Never stage `docs/beta-release-notes.md`.
- Commit with `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit -F <msgfile> -- <paths>`
  (`git add` new files first). The message ends with exactly `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Files UTF-8 without BOM, LF endings. Never PowerShell `Set-Content`/`Out-File`.
- Tests never touch a real serial port, the real Hantek or service, `%APPDATA%\freescope`,
  `%LOCALAPPDATA%\freescope` or `Documents\FreeScope`. Never `monkeypatch.undo()`. One pytest process at a
  time, with `QT_QPA_PLATFORM=offscreen`. Never leave background commands running.
- Math never sends anything to an instrument (199C TrendPlot recordings stop on any QM/QW).
- Math results are never written into the `.npz`; only definitions go in the sidecar.
- Up to 4 math channels, ids `M1`–`M4`; ids never renumber; `+ Math` takes the lowest free id; a math
  channel may reference only a lower-numbered one.
- Native input names stay: CH1/CH2 (Hantek), A–D (190), A/B (123, 199C). Math inputs are waveform traces
  only (integer channels 1–4), never 199C R-slots.
- A newer sidecar's unknown `op` is kept verbatim and shown unavailable, never dropped.
- Sidecars without `math` load as no math; older Scope Desks ignore the new key.

## Review Focus

1. Inputs that differ in length, sample rate or trigger index (a 190 A/B pair, Hantek deep vs short) — math
   on the first input's time grid, NaN outside the common span, no exception. Test in Task 1.
2. A sidecar holding an unknown op, edited in Analyse on another math channel — the unknown entry survives
   byte-for-byte in the rewritten list. Tests in Task 1 (round-trip) and Task 2 (`set_math`).
3. Divide by zero, all-NaN results, empty traces — NaN samples, cursor readout "–", Fit signals does not
   raise. Tests in Task 1 and Task 3.
4. Removing a math channel another references — blocked with the tooltip naming the user. Test in Task 4.
5. A page edit while that capture is still saving — applied after the save lands, not lost. Test in Task 5.

---

### Task 1: Math engine (Qt-free)

**Files:**
- Create: `src/freescope/desk/math_channels.py`
- Test: `tests/desk/test_math_channels.py`

**Interfaces:**
- Produces (used by every later task):
  - `MATH_IDS = ("M1", "M2", "M3", "M4")`, `MAX_MATH = 4`, `UNIT_MAX = 8`
  - `OPS: dict[str, OpSpec]` with `OpSpec(arity: int, menu_label: str, params: tuple[str, ...])` for ops
    `add sub mul div` (arity 2, no params), `neg abs integrate derivative` (arity 1, no params),
    `scale` (arity 1, params `a`, `b`, `unit`), `lowpass highpass` (arity 1, param `fc` in Hz).
  - `@dataclass(frozen=True) class MathDef: id: str; expr: dict; label: str = ""` with
    `op -> str` and `args -> list[dict]` properties (leaves `{"ch": n}` / `{"math": "Mk"}`), `params -> dict`.
  - `parse_defs(raw: object) -> list[MathDef]` — tolerant: drops entries that are not dicts or whose `id`
    is not in `MATH_IDS` or repeats; keeps unknown ops; sorts by id.
  - `to_json(defs: list[MathDef]) -> list[dict]` — exact inverse for parsed input (an unknown op's dict
    comes back unchanged).
  - `display_name(d: MathDef, name_of: Callable[[int], str]) -> str` — `label` if set, else the generated
    name (table below).
  - `result_unit(d: MathDef, unit_of: Callable[[int | str], str | None]) -> str | None` — None when the
    combination is not allowed.
  - `evaluate(defs: list[MathDef], traces: dict[int, Trace], name_of: Callable[[int], str] = lambda c: f"CH{c}") -> dict[str, Trace | str]`
    — every def's id maps to its result `Trace` or a reason string (exact texts below). Evaluates in id
    order so `{"math": "Mk"}` sees earlier results.
  - `all_traces(traces: dict[int, Trace], defs: list[MathDef], name_of=...) -> dict[int | str, Trace]` —
    inputs, then available math results by id.
  - `next_free_id(defs) -> str | None`, `users_of(defs, mid: str) -> list[str]`
  - `default_def(mid: str, traces: dict[int, Trace]) -> MathDef` — `sub` of the two lowest input channels
    that share a unit; otherwise `scale` of the lowest input with `a=1, b=0, unit=""`.
  - `class DeviceMath` (see Task 2 — defined there, in `config.py`).

**Generated names** (`x`, `y` = input name or math id): add `x + y`; sub `x − y`; mul `x × y`; div `x ÷ y`;
neg `−x`; abs `|x|`; integrate `∫ x`; derivative `d/dt x`; scale `a·x` then ` + b` / ` − |b|` when b ≠ 0,
and just `x` when a = 1 and b = 0 (numbers with `:g`); lowpass `LP {fc} x`, highpass `HP {fc} x` with fc
via the existing `quantities.eng` + `Hz` (e.g. `LP 1 kHz CH1`). Unknown op: `?{op}`.

**Units:** add/sub need equal units, else None. mul: lookup `{(V,A):W,(A,V):W,(V,V):V²,(A,A):A²}`, else
`u1·u2`. div: equal units → `""` (a ratio); `{(V,A):Ω,(W,V):A,(W,A):V}`, else `u1/u2`. integrate:
`{W:J, A:C}`, else `u·s`. derivative: `u/s`. neg/abs/filters: same. scale: `params["unit"]` if non-empty
(trimmed, at most `UNIT_MAX` chars) else the input's.

**Reason texts** (exact): missing input `needs {name}`; missing/unavailable math ref `needs {Mk}`;
unit mismatch `{x} and {y} are in different units`; bad filter cutoff `cutoff must be between 0 and {eng(srate/2)}Hz`;
unknown op `made by a newer Scope Desk ({op})`; bad parameter `invalid {param}`.

**Numerics:** midpoint `volts` only (result `envelope=None`). Two-input ops resample the second input onto
the first's time-from-trigger grid with `np.interp(..., left=nan, right=nan)` unless srate, trigger index
and length all match (as `plot._compute_diff_trace` does today). div: `np.divide` with `where=y != 0`,
NaN elsewhere. integrate: cumulative trapezoid from the first sample, NaN samples contribute 0 and stay
NaN. derivative: `np.gradient(v) * srate`. Filters: zero-phase FFT filter, magnitude
`1/sqrt(1+(f/fc)^4)` (low-pass) or `1 − that` (high-pass), NaNs linearly interpolated before and restored
after, reflect-pad by `min(n, max(16, n//10))` samples each side. Result `Trace(channel=0, srate, vdiv,
offset, trigger_offset, sample_resolution, unit)` from the first input, `volts` float64.

- [ ] **Step 1: Write the failing tests** in `tests/desk/test_math_channels.py`:
  - `test_round_trip_keeps_unknown_op`: `to_json(parse_defs(raw)) == raw` for a list with a `mul` and a
    `{"id":"M2","expr":{"op":"fft3d","args":[{"ch":1}],"x":1}}`.
  - `test_parse_drops_malformed`: non-dicts, id `"M9"`, a repeated `"M1"` are dropped; result sorted.
  - `test_names`: `CH1 × CH2`, `∫ M1`, `10·C + 0.5` (a=10,b=0.5), `C` (a=1,b=0), `LP 1 kHz CH1`, label wins.
  - `test_units`: V×A→W, V÷V→"", ∫W→J, ∫V→V·s, d/dt V→V/s, V+A→None, scale unit override `"A"`.
  - `test_evaluate_aligned`: two equal 1000-sample traces, `mul` equals elementwise product.
  - `test_evaluate_mismatched_grids` (Review Focus 1): CH2 half the srate and shorter → result length = CH1's,
    NaN outside CH2's span, finite inside, no exception.
  - `test_div_by_zero_nan` (Review Focus 3): zeros in the divisor give NaN there only.
  - `test_chain_and_missing`: M2 = ∫ M1 evaluates; with CH2 absent M1 reason `needs CH2`, M2 `needs M1`.
  - `test_integrate_derivative_sine`: ∫ of a 1 kHz sine at 1 MS/s matches `(1−cos)/ω` within 1e-3 relative
    to peak; d/dt matches `ω cos` within 1 %.
  - `test_lowpass_highpass`: 1 kHz + 100 kHz mix, LP 10 kHz keeps 1 kHz amplitude within 2 %, kills 100 kHz
    below 2 %; HP the reverse; NaN positions restored; fc ≥ srate/2 gives the cutoff reason.
  - `test_envelope_uses_midpoint`: a trace with an envelope → result `envelope is None`, uses `volts`.
  - `test_ids_and_users`: `next_free_id` fills gaps (M1, M3 → M2), None at four; `users_of` finds M2 using M1.
  - `test_default_def`: two V inputs → `sub` 1,2; one A and one V → `scale` of 1.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_math_channels.py -q` — FAIL (module missing).
- [ ] **Step 3: Implement** `math_channels.py` to the interfaces above (Qt-free: numpy, `waveform.Trace`,
  `quantities.eng` only).
- [ ] **Step 4: Run** the same command — all PASS.
- [ ] **Step 5: Commit** `math_channels.py` and its test: "Math channels: Qt-free engine (definitions, units, evaluation)".

### Task 2: Storage — sidecar, device setup, stored analyses

**Files:**
- Modify: `src/freescope/desk/library.py` (`CaptureRecord`, `_write_sidecar`, `_parse_sidecar`, `save_capture`, new `set_math`)
- Modify: `src/freescope/desk/config.py` (`DeskConfig.math`, load/save, new `DeviceMath`)
- Modify: `src/freescope/desk/analyses.py` (`entry`, `rerun`, new `refresh_math_entries`)
- Test: `tests/desk/test_library.py`, `tests/desk/test_config.py` (create if absent), `tests/desk/test_analyses.py`

**Interfaces:**
- Consumes: Task 1 `MathDef`, `parse_defs`, `to_json`, `evaluate`.
- Produces:
  - `CaptureRecord.math: list[dict] = field(default_factory=list)` (raw JSON form). Sidecar key `"math"`,
    written only when non-empty; parsed with `to_json(parse_defs(...))`.
  - `Library.save_capture(..., math: list[dict] | None = None)`.
  - `Library.set_math(rec, math: list[dict], analyses: list[dict] | None = None) -> CaptureRecord` — one
    `_update` writing `math` (and `analyses` when given); updates `rec.math`/`rec.analyses` in place like
    `add_analysis` does.
  - `DeskConfig.math: dict[str, list[dict]]` (device id → raw list); `load` keeps only str keys with list
    values; `save` writes it.
  - `class DeviceMath` in `config.py`: `__init__(self, config: DeskConfig, save: Callable[[], None] | None = None)`;
    `get(device_id: str) -> list[dict]` (a copy); `set(device_id: str, math: list[dict]) -> None` (stores a
    copy, calls `save` (default `config.save`), swallowing and logging `OSError`).
  - `analyses.entry(result, *, channel: int | str | None = None, math: dict | None = None) -> dict` — the
    given channel overrides `result.channel`; `math` (the def's JSON) is stored under `"math"`.
  - `analyses.rerun(e, capture, math: list[dict] = ()) -> AnalysisResult` — channel `"Mk"` evaluates the
    capture's current `math` and runs on that trace; unavailable → `AnalysisResult` with `error` = the reason.
  - `analyses.refresh_math_entries(entries: list, math: list[dict], capture) -> list` — entries on a math id
    no longer in `math` are dropped; entries whose stored `"math"` differs from the current def are re-run
    and replaced (new `"math"` snapshot); everything else unchanged and in order.

- [ ] **Step 1: Failing tests:**
  - `test_library.py::test_math_round_trip`: `save_capture(..., math=[mul])` → reloaded record `.math == [mul]`;
    a sidecar without `math` → `[]`; a save without math writes no `"math"` key.
  - `test_library.py::test_set_math_keeps_unknown_op` (Review Focus 2): a sidecar with `[mul, unknown]`;
    `set_math(rec, [new_mul, unknown])` → file's `math[1]` equals the unknown dict exactly; name, notes,
    analyses untouched.
  - `test_config.py::test_device_math_persists`: `DeviceMath(cfg).set("fluke1", [mul])`, reload the config
    from its temp path → `get("fluke1") == [mul]`, `get("hantek") == []`; a non-list value in the file is ignored.
  - `test_analyses.py::test_entry_and_rerun_on_math`: run `measurements` on an M1 = CH1 × CH2 trace,
    `entry(res, channel="M1", math=m1)` has `"channel": "M1"`, `"math": m1`; `rerun(e, cap, [m1])` gives
    the same summary; `rerun` with M1 missing returns an error result, not an exception.
  - `test_analyses.py::test_refresh_math_entries`: an entry on M1 is re-run when M1 changes mul→add, dropped
    when M1 is removed; an int-channel entry is untouched.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_library.py tests/desk/test_config.py tests/desk/test_analyses.py -q` — the new tests FAIL.
- [ ] **Step 3: Implement** the interfaces above.
- [ ] **Step 4: Run** the same command plus `tests/desk/test_library_locking.py tests/desk/test_report.py` — all PASS.
- [ ] **Step 5: Commit** "Math channels: definitions in the sidecar, per-device setup, analyses on math".

### Task 3: WaveformView draws math (replaces A − B)

**Files:**
- Modify: `src/freescope/desk/plot.py` (remove the diff/flip code, `_compute_diff_trace`, `DIFF_COLOURS`, `_DIFF_COL`; add math)
- Modify: `src/freescope/desk/colours.py` (`math_colour(mid: str, dark: bool) -> str`, `MATH_COLOURS`)
- Test: `tests/desk/test_plot.py` (rewrite the A − B tests as math tests), `tests/desk/test_colours.py`;
  adjust `tests/desk/test_bench_view.py`, `test_fluke_panel.py`, `test_fluke190_panel.py`,
  `tests/hardware/test_logging_hw.py` where they use the removed names.

**Interfaces:**
- Consumes: Task 1 `parse_defs`, `evaluate`, `display_name`, `result_unit`.
- Produces (Task 4–6 use these):
  - `WaveformView.set_math(math: list[dict]) -> None` — replace the definitions (raw JSON form), recompute,
    redraw; does NOT emit `math_changed`. `show_capture` keeps the current definitions and recomputes.
  - `WaveformView.math() -> list[dict]`, `WaveformView.math_traces() -> dict[str, Trace]` (available only),
    `WaveformView.math_status() -> dict[str, str | None]` (None = available, else the reason).
  - `WaveformView.math_changed = Signal(list)` — emitted only by user edits (Task 4 wires the bar).
  - `WaveformView.set_math_visible(mid: str, visible: bool)`, `math_visible(mid) -> bool` (view-only state, not saved).
  - `set_emphasis(channel: int | str | None)` accepts math ids.
  - `MATH_COLOURS`: four colours per theme; M1 = today's diff magenta (`#e070d8` dark, `#8a2585` light);
    each ≥ 3:1 `colours.contrast` against the plot background and ≥ 1.5:1 against every channel colour
    and the cursor colour, in both themes.

Behaviour: math curves are dashed, in `math_colour`, in the left view (`self._views[1]`), take part in Fit
signals and in Scope view exactly as the diff trace does today (left axis label gains `· {name}` / its own
coloured label when no left input is shown), one readout column per available visible math channel
(header `"{id} {name}"`, values in its unit), the compact readout includes them. Live skip rule: when
`set_capture_info(..., live=True)` is in force, if the last math evaluation took longer than half the
interval since the previous `show_capture`, this frame's math is skipped and the previous curves stay; the
clock is `time.perf_counter`, injectable as `self._clock` for tests.

- [ ] **Step 1: Failing tests** (`test_plot.py`):
  - `test_set_math_draws_curve_and_readout`: CH1/CH2 capture, `set_math([M1 mul])` → `math_traces()["M1"]`
    equals the product, a curve exists with the M1 colour, `readout_text()` contains `M1 CH1 × CH2` and a
    `W` value when units are V and A.
  - `test_math_survives_show_capture`: a second `show_capture` keeps M1 and recomputes it.
  - `test_unavailable_math_has_no_curve`: one-channel capture → `math_status()["M1"] == "needs CH2"`, no
    readout column.
  - `test_all_nan_math_fit_does_not_raise` (Review Focus 3): M1 = CH1 ÷ zero trace → `fit()` and
    `reset_view()` run, readout shows `–`.
  - `test_math_visible_toggle`: hidden M1 → curve hidden, no column; shown again → back.
  - `test_live_skip_rule`: fake clock makes evaluation slow → the next live frame keeps the previous M1
    data; a non-live `show_capture` always recomputes.
  - `test_math_names_follow_channel_names`: with `set_channel_names({1:"A",2:"B"})`, readout header `M1 A × B`.
  - `test_colours.py::test_math_colours_contrast`: the contrast rules above for all four in both themes.
  - Port every existing A − B test that still describes wanted behaviour (axis labels, emphasis, scaling)
    to the M1 = sub equivalent; delete the Flip tests.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_plot.py tests/desk/test_colours.py -q` — new tests FAIL.
- [ ] **Step 3: Implement**; remove the diff/flip widgets (the Math group is rebuilt in Task 4; until then
  it shows only the `Math:` label).
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — all PASS.
- [ ] **Step 5: Commit** "WaveformView: math channels replace the A − B toggle".

### Task 4: Math bar and editor

**Files:**
- Create: `src/freescope/desk/math_bar.py`
- Modify: `src/freescope/desk/plot.py` (host the bar in the Math group of `_BottomBarLayout`)
- Test: `tests/desk/test_math_bar.py`

**Interfaces:**
- Consumes: Task 1 (`OPS`, `next_free_id`, `users_of`, `default_def`, `display_name`, `result_unit`),
  Task 3 (`set_math`, `math_changed`, `set_math_visible`, `math_status`).
- Produces:
  - `class MathBar(QWidget)`: `changed = Signal(list)` (new raw list), `visibility_changed = Signal(str, bool)`;
    `set_state(math: list[dict], status: dict[str, str | None], inputs: dict[int, tuple[str, str]], visible: dict[str, bool])`;
    `set_editable(editable: bool)`; `apply_theme(dark: bool)`; attributes `chips: dict[str, MathChip]`, `add_button: QPushButton`.
  - `class MathChip(QWidget)`: `toggle: QPushButton` (checkable, text `"{id}  {name}  {unit}"`, tooltip the
    reason when unavailable, disabled then), `menu_button: QToolButton` (`▾`, hidden when not editable).
  - `class MathEditor(QDialog)`: `__init__(self, mid, current: dict | None, math: list[dict], inputs, parent=None)`;
    widgets `function_combo`, `input_combos: list[QComboBox]` (inputs by name, then math ids lower than
    `mid`), `swap_button` (two-input ops), `a_edit`, `b_edit`, `unit_edit` (scale), `fc_edit` (filters, Hz,
    accepts `1k`/`1e3`), `label_edit`, `remove_button`, OK/Cancel; `result() -> dict | None` (None = remove).
    Add/sub input pairs with different units are disabled in the combo with the units reason as tooltip.
  - `WaveformView.set_math_editable(editable: bool)` (Bench lanes pass False); `WaveformView.math_bar`.

Behaviour: `+ Math` (`add_button`, disabled at four, tooltip "Up to four math channels") opens the editor
for `next_free_id` preset to `default_def`; OK appends and emits `changed`. `▾` opens the editor for that
chip. Remove is disabled with tooltip `"{users} uses {id}"` (e.g. `M2 uses M1`) when `users_of` is non-empty.
The view re-emits `changed` as `math_changed` after applying it.

- [ ] **Step 1: Failing tests** (`test_math_bar.py`, pytest-qt, editor driven without `exec()` by calling its
  accept path):
  - `test_add_math_presets_subtract`: view with CH1/CH2 V → `add_button.click()` path yields `M1` = `sub`
    1, 2; `math_changed` emitted once with it.
  - `test_add_disabled_at_four`.
  - `test_remove_blocked_when_referenced` (Review Focus 4): M1 and M2 = ∫ M1 → M1's editor `remove_button`
    disabled, tooltip `M2 uses M1`.
  - `test_unit_mismatch_pair_disabled`: CH1 V, CH2 A, function add → the CH2 entry in the second input
    combo is disabled.
  - `test_chip_toggle_hides_curve`: unchecking M1's toggle hides it (`math_visible("M1") is False`).
  - `test_not_editable_hides_menus`: `set_math_editable(False)` → no `+ Math`, no `▾`.
  - `test_fc_accepts_suffix`: `fc_edit` text `1k` → stored `fc == 1000.0`.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_math_bar.py -q` — FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — all PASS.
- [ ] **Step 5: Commit** "Math bar: chips, + Math and the math editor".

### Task 5: Device pages keep their math and save it

**Files:**
- Modify: `src/freescope/desk/window.py` (create `DeviceMath(config)`, pass it on; pass `math_for` to `LogWorker`)
- Modify: `src/freescope/desk/capture_tab.py` (Hantek page, device id `HANTEK.id`)
- Modify: `src/freescope/desk/fluke_panel.py` (every Fluke model, device id `config.id`), `instruments_page.py` (pass through)
- Modify: `src/freescope/desk/bench_view.py` (lanes show math, not editable)
- Modify: `src/freescope/desk/log_worker.py` (`__init__(..., math_for: Callable[[str], list[dict]] | None = None)`;
  `save` passes `math=math_for(instrument)`)
- Test: `tests/desk/test_capture_tab.py`, `test_fluke_panel.py`, `test_fluke_199c.py`, `test_bench_view.py`, `test_log_worker.py`, `test_window.py`

**Interfaces:**
- Consumes: Task 2 `DeviceMath`, `save_capture(math=)`, `set_math`, `refresh_math_entries`; Task 3/4 view API.
- Produces: `CaptureTab(..., device_math: DeviceMath | None = None)`, `FlukePanel(..., device_math: DeviceMath | None = None)`;
  `Lane.show_capture(cap, *, name=None, settings=None, math: list[dict] | None = None)`.

Behaviour: each page's view starts with `device_math.get(id)`. Every save from the page (capture, Capture
all, Live save) passes `math=view.math()`. On `view.math_changed`: `device_math.set(id, new)`, then rewrite
the shown record with `library.set_math(rec, new, refresh_math_entries(rec.analyses, new, cap))`; while
that record's save is still running, hold the newest list and apply it in the save's completion handler;
on failure show `Math not saved to {name}: {error}` in the page's status row (Fluke) or status label
(Hantek) and keep the device setup. Removing a math channel that has stored analyses on the shown capture
asks first: `Remove {id}? {n} stored analyses on {id} in this capture will be removed too.` Bench lanes call
`set_math_editable(False)` and show the record's `math` (saved capture) or the device's setup (no record yet).

- [ ] **Step 1: Failing tests:**
  - `test_capture_tab.py::test_capture_saves_device_math`: device math `[mul]` → saved record `.math == [mul]`; Live save too.
  - `test_fluke_panel.py::test_math_edit_rewrites_shown_capture`: capture saved, then `view.math_changed`
    with `[sub]` → `DeviceMath.get(id) == [sub]` and the record's sidecar `math == [sub]`; an older capture's
    sidecar unchanged.
  - `test_fluke_panel.py::test_math_edit_during_save_waits` (Review Focus 5): hold the save task open, edit
    math, release → sidecar has the edited math.
  - `test_fluke_panel.py::test_math_rewrite_failure_message`: `set_math` raising `OSError("locked")` → status
    row shows `Math not saved to … locked`, device setup changed.
  - `test_fluke_199c.py::test_math_sends_nothing`: editing and evaluating math on a 199C page with a fake
    worker records no worker calls.
  - Per-device isolation: two Fluke panels, editing one leaves the other's `view.math()` unchanged.
  - `test_bench_view.py::test_lane_shows_record_math_read_only`.
  - `test_log_worker.py::test_logged_waveform_carries_device_math`.
- [ ] **Step 2: Run** the listed test files — new tests FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — all PASS.
- [ ] **Step 5: Commit** "Device pages keep their math setup and save it with each capture".

### Task 6: Analyse tab

**Files:**
- Modify: `src/freescope/desk/analyse_tab.py`
- Test: `tests/desk/test_analyse_tab.py`

**Interfaces:**
- Consumes: Task 1 `all_traces`; Task 2 `set_math`, `entry(channel=, math=)`, `refresh_math_entries`; Task 3/4 view API.

Behaviour: loading a record calls `view.set_math(rec.math)` (no math → empty bar). The channel picker lists
inputs, then each available math channel (`"{id}  {name}"`, data = the id string, icon in `math_colour`);
one internal `_trace_for(ch: int | str) -> Trace` replaces the `self._cap.channel(int(...))` calls; the
unit rules (tools that need volts greyed) use the math unit. Runs on math store `entry(res, channel=id,
math=def)`. `view.math_changed` → `library.set_math(rec, new, refresh_math_entries(...))`, then refill the
picker and stored list; the same removal confirmation as Task 5. Stored entries on math show
`"{tool} on {id} ({name})"` via the existing describe path. Never touches the device setup.

- [ ] **Step 1: Failing tests:**
  - `test_analyse_shows_record_math`: record with `[mul]` → picker has `M1`, view has the curve.
  - `test_spectrum_on_math_channel`: M1 = CH1 − CH2 (V) → Spectrum runs and stores `channel "M1"`.
  - `test_edit_math_in_analyse_writes_sidecar_only`: edit → sidecar updated, a `DeviceMath` passed to the
    window untouched; a stored M1 analysis re-run with the new definition.
  - `test_record_without_math`: legacy record → no math chips, picker inputs only.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_analyse_tab.py -q` — FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — all PASS.
- [ ] **Step 5: Commit** "Analyse: math channels in the picker, analyses on math, editing a capture's math".

### Task 7: Excel report and CSV

**Files:**
- Modify: `src/freescope/desk/report.py`
- Test: `tests/desk/test_report.py`

**Interfaces:**
- Consumes: Task 1 `all_traces`, `display_name`, `parse_defs`; Task 2 `rerun(e, cap, math)`; Task 3 `colours.math_colour`.

Behaviour: in `_record_block`, iterate `all_traces(cap.traces, parse_defs(rec.math), name_of)` wherever it
iterates `cap.traces` today (key numbers, charts, "All channels" overlay, CSVs). `name_of("M1")` =
`"M1 {name}"`; colours and tints from `math_colour` (light theme, as the report uses for inputs). CSV
`{stem}_m1.csv` per available math channel via `write_trace_csv`. Stored analyses on math re-run through
`rerun(e, cap, rec.math)`; an unavailable one prints its reason as the problem line.

- [ ] **Step 1: Failing tests:**
  - `test_report_includes_math_channel`: record with M1 = A × B (V, A) → workbook key-number block has a
    `M1 A × B` row in `W`, a chart series named for it in the M1 colour, and `…_m1.csv` with the product.
  - `test_report_unavailable_math_skipped`: M1 needing CH2 on a one-channel capture → no M1 row, no CSV, no error.
  - `test_report_math_analysis_entry`: a stored `measurements` entry on M1 appears with values.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_report.py -q` — FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_report.py tests/desk/test_report_tab.py -q` — PASS.
- [ ] **Step 5: Commit** "Report: math channels in key numbers, charts and CSVs".

### Task 8: Help, README, screenshots, full suite

**Files:**
- Modify: `src/freescope/desk/help.html` (the Waveform viewer item's Math sentence), `README.md` (Math wording)
- Modify: `docs/images/freescope-demo-instruments.png` (re-shot via the existing demo/screenshot script with temp
  `FREESCOPE_DESK_CONFIG`, `FREESCOPE_INSTRUMENTS`, `FREESCOPE_SERVICE_DIR`)
- Test: `tests/desk/test_help_text.py`

- [ ] **Step 1: Failing test** `test_help_text.py::test_help_describes_math_channels`: help mentions `+ Math`,
  `M1`, and no longer mentions `Flip`.
- [ ] **Step 2: Run it** — FAIL.
- [ ] **Step 3: Write** the help sentence: up to four math channels per device (functions listed), kept for
  that device and saved with each capture, editable per capture in Analyse, usable in Analyse and reports.
  Mirror it in README. Re-shoot the screenshot with M1 set on the demo Hantek.
- [ ] **Step 4: Run** the full suite in two halves: `QT_QPA_PLATFORM=offscreen python -m pytest --ignore=tests/desk -q`
  then `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — both PASS (record the counts).
- [ ] **Step 5: Commit** "Help, README and screenshot: math channels".
