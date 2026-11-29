# Fluke 190 Groundwork and Setup Follow-ups (Plan 5 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prove the shared Fluke ScopeMeter layer does not assume the 123's numbers by adding a Fluke 190 Series II model profile and a simulated 190 built from Fluke's documented tables; keep the 190 out of Add instrument until it has been tried on a real meter; and close any setup-decode follow-ups left by Plan 1 Task 10.

**Architecture:** Move every model-specific number out of `Fluke123` into a `FlukeProfile` (trace numbers by mode and channel, reading numbers, screen formats, baud handling, setup registers, identity match, extra commands). `FlukeScopeMeter(link, profile)` holds the behaviour; `Fluke123` becomes `FlukeScopeMeter` with `PROFILE_123` (its public API and behaviour unchanged). `PROFILE_190_II` and a `FakeFluke190Port` exercise the same code with four channels, 16-bit traces, different trace/reading numbers and no `PC`.

**Tech Stack:** Python 3.10; Plans 1–4 code.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (section 7; 5.5 follow-ups). Source for every 190 number: Fluke's 2012 "190 family remote control and programming reference", https://media.fluke.com/d602147f-0db6-43c4-8d91-b10800c14f4e_original%20file.pdf — the implementer reads it and cites the page next to each table entry in `profiles.py`. **Depends on:** Plans 1–4.

## Global Constraints

- Fluke 123 behaviour, CLI output, saved files and every Plan 1–4 test stay identical (A1 for the 123): the refactor is proven by the existing suite passing unchanged.
- Fluke 190 Series II only (190-xx2 two-channel, 190-xx4 four-channel). The original 190 and 19xB/C differ again (trace 12/22 meanings, maths trace 30, PNG screens) and are out of scope; the profile structure must allow them later without code changes outside `profiles.py`.
- `MODELS["fluke190"].addable` stays `False`: Add instrument, `instruments add` and `scan` never offer it. The simulator and tests are the only users until the owner (or a contributor) tries a real 190; doing so is a separate change that flips `addable` after hardware tests pass.
- Nothing in this plan sends undocumented commands (`KY`, `EM`, … listed by third-party tools): spec section 7.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A 123 code path that still hard-codes a 123 number** (QW 11/21, QM 11–28, `PC`, registers 1–10, 240×240 screen): found by running the 190 profile through every `FlukeScopeMeter` method (Task 3 `test_every_method_runs_on_190_profile`).
2. **A 190 Series II rejecting `PC`-dependent assumptions**: the link must not wait for a baud change on a model whose `PC` is accepted and ignored (Task 2 `test_no_baud_switch_when_profile_says_so`).
3. **`RS` leaving a Series II in HOLD**: `recall_setup` on the 190 profile reports that the meter is now in HOLD instead of silently showing stale data (Task 3 `test_recall_reports_hold_on_190`).
4. **Four-channel captures** (A–D) through Capture, CSV, plot labels and Report (Task 3 `test_four_channel_capture_roundtrip`).
5. **An unrecognised ScopeMeter on the port** (e.g. a 199C): refused by the identity match, never driven with the wrong profile (Task 2 `test_unknown_scopemeter_refused`).

---

### Task 1: `FlukeProfile` and the 123 profile (refactor, no behaviour change)

**Files:**
- Create: `src/freescope/instruments/fluke/profiles.py`, `src/freescope/instruments/fluke/scopemeter.py`
- Modify: `src/freescope/instruments/fluke/f123.py` (becomes a thin subclass/alias), `link.py` (identity match and baud policy come from the profile), `sim123.py` (unchanged behaviour)
- Test: `tests/fluke/test_profiles.py`; every existing `tests/fluke` test must pass unchanged

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class FlukeProfile: model_id: str; display_name: str; id_match: Callable[[str], bool]; channels: tuple[str, ...]; normal_trace: dict[str, int]; minmax_trace: dict[str, int]; trend_trace: dict[str, int]; reading_fields: dict[str, int]; screen: tuple[int, int, int]` (QP format, width, height) `; baud: Literal["switch", "fixed"]; transfer_baud: int; setup_registers: range; recall_holds: bool; extra_actions: frozenset[str]`
  - `PROFILE_123` with today's numbers (normal A/B 11/21, min/max 10/20, trend 10/20, readings 11–18/21–28, screen (0, 240, 240), `"switch"`, 19200, `range(1, 11)`, `recall_holds=False`, no extra actions, `id_match = first field == "FLUKE 123"`).
  - `class FlukeScopeMeter`: every Plan 1–4 `Fluke123` method, reading its numbers from `self.profile`; `Fluke123 = FlukeScopeMeter` bound to `PROFILE_123` (same constructor and classmethods; `MODEL`, `READING_FIELDS` still available as class attributes for existing callers).
  - `SerialLink(..., profile: FlukeProfile = PROFILE_123)`: `open()` checks `profile.id_match(identity)`; with `baud == "fixed"` it never sends `PC` and never probes other speeds.

- [ ] **Step 1: Write the failing tests:** `test_profile_123_matches_plan_1_numbers` (every number above), `test_fluke123_alias_api_unchanged` (attributes and signatures used by Plans 2–4 exist: `Fluke123.open`, `.connect`, `.READING_FIELDS`, `.MODEL`, `.capture`, `.trend`, `.hold`).
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement the move** (numbers out of methods into `PROFILE_123`). **Step 4: Run** `python -m pytest -q` — the whole suite passes unchanged.
- [ ] **Step 5: Commit** "Fluke: model numbers moved into profiles; no behaviour change".

### Task 2: Fluke 190 Series II profile and simulator

**Files:**
- Modify: `src/freescope/instruments/fluke/profiles.py` (`PROFILE_190_II`), `src/freescope/instruments/fluke/codec.py` (only if a documented 190 block detail differs — e.g. 16-bit trend samples — keep the 123 path identical)
- Create: `src/freescope/instruments/fluke/sim190.py`
- Test: `tests/fluke/test_profile_190.py`

**Interfaces:**
- Produces:
  - `PROFILE_190_II` from the 2012 reference (cite pages): channels `("A", "B", "C", "D")` (a two-channel 190-xx2 reports only A/B — the simulator option `channels=2` covers it); normal (scope) trace A/B/C/D = 10/20/50/60, persistence 12/22/52/62 (not exposed yet), reference 13/23/53/63 (not exposed), TrendPlot 11/21/31/41; `minmax_trace` = `{}` (Series II has no separate min/max scope trace — capture with `minmax=True` raises `ValueError("not available on Fluke 190 Series II")`); readings `A.main`/`B.main`/`C.main`/`D.main` = 11/21/31/41 (cursor readings 61–76 left for later); screen = Epson `QP 0,0` with the Series II screen size from the manual; `baud = "fixed"`; setup registers per the manual (1–15 documented; models with 1–30 accept more — use the documented 1–15 bound); `recall_holds = True`; `extra_actions = {"hold"}` (`HO`); `id_match` = first field starts with `"FLUKE 190-"` and ends with `"2"` or `"4"` (Series II model numbers; the exact `ID` reply format is unverified — the test names it as an assumption to check on a real meter).
  - `class FakeFluke190Port(FakeFluke123Port)`: same pyserial surface; replies built from documented formats with synthetic samples (16-bit scope and trend traces, four channels, `PC` acknowledged but ignored, `HO`, `RS` → HOLD flag), `channels: int = 4`.
  - `fake_link(model="fluke190", …)` chooses the port class by model.

- [ ] **Step 1: Write the failing tests:** `test_unknown_scopemeter_refused` (`FLUKE 199C;…` → refused for both profiles), `test_190_identity_accepted`, `test_no_baud_switch_when_profile_says_so` (fake 190 `log` has no `PC`), `test_190_trace_numbers_used` (capture A,C sends `QW 10`, `QW 50`), `test_190_minmax_refused`.
- [ ] **Step 2–4:** Run — FAIL; implement; run — pass.
- [ ] **Step 5: Commit** "Fluke 190 Series II: profile and simulator from the programming reference".

### Task 3: The 190 through every layer (model description, service, CLI, GUI, logging) — simulator only

**Files:**
- Modify: `src/freescope/instruments/models.py` (`MODELS["fluke190"]`, `addable=False`), `src/freescope/instruments/fluke/scopemeter.py` (`FlukeScopeMeter.connect(..., model=…)`; `recall_setup` returns/raises per `recall_holds`), `src/freescope/service/app.py` (`--fake` additionally serves a simulated `fluke190` only when env `FREESCOPE_FAKE_FLUKE190=1`, so the default fake service stays exactly Plan 2's), the CLI/GUI/logging code wherever channel lists are hard-coded to A/B (use `MODELS[...].channels`)
- Test: `tests/fluke/test_190_layers.py`

**Interfaces:**
- Produces: `MODELS["fluke190"]` (`"Fluke 190 Series II"`, serial, `("A", "B", "C", "D")`, captures `{"normal", "trend"}`, readings from `PROFILE_190_II.reading_fields`, actions as the 123's plus `"hold"`, `decodable_setup=False`, `addable=False`). `recall_setup` on a `recall_holds` profile returns normally and the CLI/GUI say "the meter is now in HOLD (press HOLD/RUN or Arm to continue)".

- [ ] **Step 1: Write the failing tests:** `test_every_method_runs_on_190_profile` (each `FlukeScopeMeter` public method on the fake 190: returns or raises a documented, explained error — never a KeyError/IndexError from a 123 number), `test_four_channel_capture_roundtrip` (capture "ABCD" → channels 1–4 labelled A–D; `write_fluke_csv` has four channel column groups; Plan 3 `channel_label` gives A–D; Report renders four headings), `test_recall_reports_hold_on_190`, `test_190_not_addable` (registry `add_instrument("fluke190", …)` refused; `scan` maps a 190 identity to nothing), `test_fake_service_can_serve_190_when_asked`, `test_log_reads_190_main_readings` (Plan 4 `FlukeSource` over the fake 190).
- [ ] **Step 2–4:** Run — FAIL; implement; run the full suite — pass.
- [ ] **Step 5: Commit** "Fluke 190: model description and simulated runs through service, CLI, GUI and logging".

### Task 4: Setup-decode follow-ups from Plan 1

**Files:**
- Modify: `src/freescope/instruments/fluke/setup_map_123.py`, `tests/fluke/test_setup_map.py`, `docs/hardware-notes.md`

- [ ] **Step 1: List the follow-ups** recorded in `docs/hardware-notes.md` by Plan 1 Task 10 Step 3 (setup nodes not identified). If the list is empty, mark this task done with a note in the commit message and skip to Step 5.
- [ ] **Step 2: Bench session with the owner** for each listed node: the same before/after `QS` method as Plan 1 (one setting changed at a time on the meter), saving each pair as fixtures.
- [ ] **Step 3: Write the failing tests** — each new fixture pair decodes to the expected setting names and values.
- [ ] **Step 4: Run** — FAIL; extend the map; run — pass. Nodes still unclear stay listed, not guessed.
- [ ] **Step 5: Docs, full suite, ruff; commit** "Fluke 123: remaining setup nodes decoded" (or "…: no follow-ups outstanding").
