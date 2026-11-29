# Fluke 190 Groundwork and Setup Follow-ups (Plan 5 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prove the shared Fluke ScopeMeter layer does not assume the 123's numbers or framing by adding a Fluke 190 Series II model profile and a simulated four-channel 190 built from Fluke's documented formats; keep the 190 out of Add instrument until it has been tried on a real meter; and close any setup-decode follow-ups left by Plan 1 Task 10.

**Architecture:** Move every model-specific number and framing rule out of `Fluke123` into a `FlukeProfile` (trace numbers, reading slots and names, block framing, admin layout, trend tuple size, screen format and size, baud policy, setup register rules, capability flags, identity match). `FlukeScopeMeter(link, profile)` holds the behaviour; `Fluke123` becomes a thin subclass bound to `PROFILE_123` with its existing signatures. `PROFILE_190_II` and an explicit `FakeFluke190Port` exercise the same code with four inputs, four-byte sample lengths, a different admin layout, 16-bit TrendPlot triplets, reading slots instead of channel readings, and a fixed baud.

**Tech Stack:** Python 3.10; Plans 1–4 code.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (section 7; 5.5 follow-ups). Source for every 190 fact: Fluke's 2012 "190 family remote control and programming reference", https://media.fluke.com/d602147f-0db6-43c4-8d91-b10800c14f4e_original%20file.pdf — each profile entry and fixture byte layout cites its page (pages below are the ones the round-1 review checked). **Depends on:** Plans 1–4.

## Global Constraints

- Fluke 123 behaviour, CLI output, saved files and every Plan 1–4 test stay identical (A1 for the 123): the refactor is proven by the existing suite passing unchanged.
- Fluke 190 **Series II, four-channel simulator only** (190-xx4: inputs A–D). The two-channel 190-xx2, the original 190 and the 19xB/C are out of scope; the profile structure must allow them later without changes outside `profiles.py` and the codec's framing variants.
- `MODELS["fluke190"].addable` stays `False`: Add instrument, `instruments add` and `scan` never offer it, and the persisted registry validator keeps rejecting it. A simulated 190 exists only on a fake service started with env `FREESCOPE_FAKE_FLUKE190=1`; entry points find it through the **running service's instrument list** (below), never through the registry.
- Instrument resolution (CLI `-i`, `freescope-cli fluke`, GUI list, `freescope-cli log`, Log tab): the registry **plus** any instrument the running v2 service reports in `status_v2()["instruments"]` that is not in the registry (only the opt-in fake 190 in practice). Registry validation is unchanged.
- Facts not yet verified on a real 190 are labelled in code and tests as assumptions: the exact `ID` reply, the Epson screen framing (numeric prefix and footer), and anything the manual leaves implicit.
- Nothing sends undocumented commands (`KY`, `EM`, … from third-party tools): spec section 7.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A 123 code path that still hard-codes a 123 number or framing rule** (two-byte block length, 123 admin layout, min/max pairs, QW 11/21, QM 11–28, `PC`, registers 1–10, 240×240): found by running the 190 profile through every `FlukeScopeMeter` method over the byte-level fake (Task 3 `test_every_method_runs_on_190_profile`).
2. **A fixed-baud meter driven through 123 baud logic** in open, resync, reset, recovery or close (Task 2 `test_fixed_baud_whole_lifecycle`).
3. **A 190 left in HOLD** after `RS` or `HO`, with polling or logging presenting frozen values as live (Task 3 `test_hold_state_visible_and_cleared`).
4. **Readings from a 190 slot logged under the wrong input** (slot 3 is not necessarily input C) (Task 2 `test_190_readings_named_by_slot`).
5. **The opt-in simulated 190 unreachable from the CLI, GUI or a log** although the service serves it (Task 3 `test_190_reachable_from_every_entry_point`).

---

### Task 1: `FlukeProfile`, `FlukeScopeMeter`, and the 123 profile (refactor, no behaviour change)

**Files:**
- Create: `src/freescope/instruments/fluke/profiles.py`, `src/freescope/instruments/fluke/scopemeter.py`
- Modify: `src/freescope/instruments/fluke/f123.py` (thin subclass), `link.py`, `codec.py`, `remote.py` (profile chosen from the slot model), `sim123.py` (unchanged behaviour)
- Test: `tests/fluke/test_profiles.py`; every existing test must pass unchanged

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class FlukeProfile`: `model_id: str`; `display_name: str`; `id_match: Callable[[str], bool]`; `inputs: tuple[str, ...]`; `normal_trace: dict[str, int]`; `minmax_trace: dict[str, int]`; `trend_trace: dict[str, int]`; `reading_fields: dict[str, int]` (name → QM number); `framing: Literal["123", "190"]` (sample-block header/length width and admin layout variant used by `link.py` and `codec.py`); `trend_tuple: Literal["minmax", "min_avg_max"]`; `screen: tuple[int, int, int]` (QP format, width, height); `baud: Literal["switch", "fixed"]`; `transfer_baud: int`; `qs_registers: range | None` (None = `QS` reads the active setup only); `store_registers: range` (`SS`/`RS`); `recall_holds: bool`; `trend_probe: Literal["qm13", "qw_admin"]`; `b_off_fallback: bool`; `has_cv: bool`; `screen_text_in_setup: bool`.
  - `PROFILE_123` with today's values (inputs A/B; normal 11/21; min/max 10/20; trend 10/20; readings `A.main`…`B.min_time` = 11–18/21–28; framing "123"; "minmax"; (0, 240, 240); "switch"; 19200; `qs_registers=range(1, 11)` as Plan 1 allows; `store_registers=range(1, 11)`; `recall_holds=False`; `trend_probe="qm13"`; `b_off_fallback=True`; `has_cv=True`; `screen_text_in_setup=True`; `id_match` = first `;` field == `"FLUKE 123"`).
  - `class FlukeScopeMeter`: every Plan 1–4 `Fluke123` method, reading every number and rule from `self.profile`; `@classmethod connect(cls, instrument, **Plan 2 kwargs)` — through the service, the profile comes from `ServiceFlukeLink.model` (hello reply), preserving Plan 2's no-lock connect, lazy identity, cancellable connect and `hold(wait_s)`.
  - `class Fluke123(FlukeScopeMeter)`: `PROFILE = PROFILE_123`; same constructor, `open`, `connect`, `MODEL`, `READING_FIELDS`, `hold` and every method signature Plans 1–4 use.
  - `SerialLink(..., profile: FlukeProfile = PROFILE_123, transfer_baud: int | None = None)` — `transfer_baud` still overrides the profile's (Plan 1 tests use it); `id_match` replaces the hard-coded check.

- [ ] **Step 1: Write the failing tests:** `test_profile_123_matches_plan_1_values`, `test_fluke123_is_thin_subclass` (signatures of `__init__`, `open`, `connect`, `hold`, `capture`, `trend` unchanged; class attributes present), `test_service_connect_picks_profile_from_slot_model` (fake service slot model "fluke123" → `PROFILE_123`, no identity read).
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement the move.** **Step 4: Run** `python -m pytest -q` — whole suite passes unchanged.
- [ ] **Step 5: Commit** "Fluke: model numbers and framing moved into profiles; no behaviour change".

### Task 2: Fluke 190 Series II profile, framing, and simulator

**Files:**
- Modify: `profiles.py` (`PROFILE_190_II`), `codec.py` (190 admin layout, four-byte sample length, `min_avg_max` triplets), `link.py` (BLOCKS reader takes the length width from the profile; fixed-baud lifecycle)
- Create: `src/freescope/instruments/fluke/sim190.py`, `tests/fluke/fixtures/190/` (hand-encoded blocks)
- Test: `tests/fluke/test_profile_190.py`

**Interfaces:**
- Produces:
  - `PROFILE_190_II` (four-channel): inputs `("A", "B", "C", "D")`; scope trace A–D = 10/20/50/60 (p. 41); TrendPlot 11/21/31/41 (p. 41); `minmax_trace = {}` (min/max capture refused: `ValueError("not available on Fluke 190 Series II")`); readings named by **display slot**, not input: `R1`, `R2`, `R3`, `R4` = QM 11/21/31/41 (pp. 29–31; the slot's source input is reported by the meter separately and recorded in the reading's metadata when read — the name never claims an input); framing `"190"` (sample block header `0x81` with a four-byte length; admin layout per pp. 66–68); `trend_tuple="min_avg_max"` (16-bit triplets, p. 68); screen `(0, 320, 240)` (pp. 34–36; Epson framing — numeric prefix and footer — is an **assumption to verify on hardware**); `baud="fixed"` (pp. 25, 44: `PC` accepted and ignored); `qs_registers=None` (`QS` active setup only, p. 40); `store_registers=range(1, 16)` (pp. 26, 48); `recall_holds=True` (p. 48); `trend_probe="qw_admin"` (TrendPlot is on when `QW 11,S`'s trace_result is 2 — no `QM 13`, which the 190 table does not define); `b_off_fallback=False`; `has_cv=False` (not documented for the 190); `screen_text_in_setup=False`; `id_match` = first field starts with `"FLUKE 190-"` and ends with `"4"` (assumption: exact `ID` format unverified).
  - Fixed baud through the whole link lifecycle: `open`, `resync`, `settle_command`, recovery after an abort, and `close` never send `PC` and never probe other speeds.
  - `class FakeFluke190Port`: reuses `FakeFluke123Port`'s transport machinery (pyserial surface, ESC/busy, pacing, interrupts) but has its **own explicit command table**: `ID`, `IS` (with bit 8 = HOLD, p. 21/23), `ST`, `QM 11/21/31/41` (each with its source input in the reply metadata as documented), `QW` scope and TrendPlot traces A–D encoded per pp. 41/66–68 with synthetic 16-bit samples, `QS`/`PS` (active setup), `SS`/`RS` 1–15 (`RS` sets HOLD), `HO` (sets HOLD), `AT` (clears HOLD), `AS`, `DS`, `RI`, `QP 0,0` (Epson, 320×240, assumed framing), `RD`/`RT`/`WD`/`WT`, `GL`/`GR`, `PC` (ack, ignored). Anything else, including `CV` and `QM 13`, → ack 1 with error word 1.
  - `fake_link(model="fluke190", …)` chooses the fake and profile by model.
  - Hand-encoded fixtures in `tests/fluke/fixtures/190/` (scope trace with known counts and resolution; TrendPlot triplets with an invalid marker), built byte-by-byte from the manual's tables independently of the codec.

- [ ] **Step 1: Write the failing tests:** `test_190_scope_block_decodes_through_serial_exchange` (fixture via the fake: scaled values, record count), `test_190_trend_triplets_and_markers`, `test_unknown_scopemeter_refused` (`FLUKE 199C;…`), `test_190_identity_accepted`, `test_fixed_baud_whole_lifecycle` (fake log after open, `settle_command("RI")`, an aborted transfer's recovery, and close: no `PC`, opener called once at one baud), `test_190_trace_numbers_used` (capture `"AC"` sends `QW 10`, `QW 50`), `test_190_minmax_refused`, `test_190_readings_named_by_slot` (`R3` read with source "A" reported → value under `R3`, metadata source A), `test_190_unsupported_commands_refused` (`CV`, `QM 13`), `test_190_screen_320_wide` (pixels set past column 240 survive decoding).
- [ ] **Step 2–4:** Run — FAIL; implement; run — pass.
- [ ] **Step 5: Commit** "Fluke 190 Series II: profile, framing and simulator from the programming reference".

### Task 3: The 190 through every layer — simulator only

**Files:**
- Modify: `src/freescope/instruments/models.py` (`MODELS["fluke190"]`, `addable=False`); `scopemeter.py` (HOLD handling, setup files, trend detection, capture rules by profile); `src/freescope/service/app.py` (`FREESCOPE_FAKE_FLUKE190=1` adds a simulated `fluke190` slot on a fake service); instrument resolution in `cli.py`, `cli_fluke.py`, `desk/instruments_page.py`, `datalog` entry points (registry + service-reported instruments); `desk/fluke_panel.py` (controls from `MODELS[...]`: inputs A–D, Min/Max hidden when `"minmax"` not in `captures`); `datalog/sources.py` and `datalog/trend.py` (profile-aware)
- Test: `tests/fluke/test_190_layers.py`

**Interfaces:**
- Produces:
  - `MODELS["fluke190"]`: `"Fluke 190 Series II"`, serial, channels `("A", "B", "C", "D")`, captures `{"normal", "trend"}`, readings `("R1", "R2", "R3", "R4")`, actions = the 123's minus `"clear-memory"`/`"cv"` as documented, plus `"freeze"`, `decodable_setup=False`, `addable=False`.
  - Acquisition HOLD (not the broker `hold()`): `FlukeScopeMeter.freeze()` sends `HO` (profiles that support it); `status()` gains `display_held: bool` from IS bit 8 for the 190 (False for the 123); `recall_setup` on a `recall_holds` profile leaves the meter held and returns normally; `arm()` (`AT`) clears it. The CLI prints and the panel shows "the meter display is held (frozen) — Arm or press HOLD/RUN to continue" whenever `display_held` is True; Plan 4's `FlukeSource.read` records each value with the error "display held: value may be frozen" while it is True.
  - Setup files for a profile with `qs_registers=None`: `setup(register)` with a register → `ValueError`; saved files additionally store `"id_model"` (the `ID` model field, e.g. `FLUKE 190-104`) and `load_setup` compares `id_model` and firmware (123 files and checks unchanged).
  - `trend_active()` uses the profile's probe; `readings()` default fields = all `reading_fields`.
  - Capture: the B-off fallback (Plan 2 Task 5 / Plan 4 `capture_available`) applies only when `profile.b_off_fallback`; a 190 capture error surfaces as is.
  - Logging: for a profile with `decodable_setup=False`, `FlukeSource.snapshot` = `{"setup sha256": …}` of the raw `QS` reply (no decoded settings, no setup text); TrendPlot export columns are prefixed with the **source instrument id** (`fluke190.A.min [V]`, `fluke190.A.avg [V]`, `fluke190.A.max [V]` for triplets), and stats a profile does not provide are omitted.

- [ ] **Step 1: Write the failing tests** (fake service with `FREESCOPE_FAKE_FLUKE190=1`): `test_every_method_runs_on_190_profile` (each public method returns or raises a documented, explained error — never a KeyError/IndexError from a 123 rule), `test_four_input_capture_roundtrip` (capture `"ABCD"` → channels 1–4 labelled A–D; `write_fluke_csv` four column groups; Report renders four headings), `test_hold_state_visible_and_cleared` (`RS 3` → `status().display_held` True and the CLI/panel message; `arm()` → False; a log row during HOLD carries the frozen note), `test_190_setup_file_checks_id_model` (same firmware, different `ID` model → refused), `test_190_not_addable` (registry `add_instrument("fluke190", …)` refused; `scan` ignores a 190 identity), `test_190_reachable_from_every_entry_point` (`freescope-cli -i fluke190 capture --npz`, `freescope-cli fluke -i fluke190 readings`, GUI list shows it and its panel captures, a `freescope-cli log --read fluke190:R1 --rows 2` completes two rows), `test_190_panel_hides_minmax_and_shows_four_inputs`, `test_190_capture_error_surfaces_without_fallback`, `test_190_log_snapshot_detects_setup_change`, `test_190_trend_export_columns`, `test_connect_to_held_190_takes_no_lock`.
- [ ] **Step 2–4:** Run — FAIL; implement; run the full suite — pass.
- [ ] **Step 5: Commit** "Fluke 190: simulated runs through service, CLI, GUI and logging".

### Task 4: Setup-decode follow-ups from Plan 1

**Files:**
- Modify: `src/freescope/instruments/fluke/setup_map_123.py`, `tests/fluke/test_setup_map.py`, `docs/hardware-notes.md`

- [ ] **Step 1: List the follow-ups** recorded in `docs/hardware-notes.md` by Plan 1 Task 10 Step 3 (setup nodes not identified). If the list is empty, mark this task done with a note in the commit message and skip to Step 5.
- [ ] **Step 2: Bench session with the owner** for each listed node: the same before/after `QS` method as Plan 1 (one setting changed at a time on the meter), saving each pair as fixtures.
- [ ] **Step 3: Write the failing tests** — each new fixture pair decodes to the expected setting names and values.
- [ ] **Step 4: Run** — FAIL; extend the map; run — pass. Nodes still unclear stay listed, not guessed.
- [ ] **Step 5: Docs, full suite, ruff; commit** "Fluke 123: remaining setup nodes decoded" (or "…: no follow-ups outstanding").
