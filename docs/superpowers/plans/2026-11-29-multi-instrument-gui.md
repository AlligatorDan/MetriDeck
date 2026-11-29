# Multi-instrument GUI (Plan 3 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** FreeScope's window drives every configured instrument: an instrument list in the Capture tab, a full Fluke 123 panel, an "All instruments" bench view with Capture all (grouped Library records), Add instrument with Scan, a per-instrument status bar, and unit/channel-label aware plots, Analyse and Report. The separate Fluke 123 tab is removed.

**Architecture:** `MainWindow`'s "Capture" tab becomes an `InstrumentsPage`: a list on the left and a `QStackedWidget` on the right holding the bench view, today's `CaptureTab` (unchanged, still `window.capture_tab`) for the Hantek, and one `FlukePanel` per configured Fluke. Each Fluke panel talks to its meter only through its own `FlukeWorker` on a `QThread` (the pattern of today's `ScopeWorker`), using Plan 2's `Fluke123.connect(..., kind="gui")`. Service status (already subscribed by `ScopeWorker`) now carries `instruments`, which drives the list dots and the status bar.

**Tech Stack:** PySide6, pyqtgraph, the existing desk modules; Plans 1–2 APIs.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (sections 5.3, 5.7, 5.9 presentation, 6). **Depends on:** Plan 1 (`Fluke123`, `TrendRecord`, `Trace.unit/envelope`), Plan 2 (`Fluke123.connect`, registry `load_instruments/add_instrument/remove_instrument/scan`, status `instruments`, `reload_instruments`).

## Global Constraints

- The Hantek panel is today's `CaptureTab` object and behaviour, reachable as `window.capture_tab`; existing desk tests keep passing (A1). Single-key shortcuts that act on the Hantek (`eventFilter`) act only while the Hantek page is shown.
- No GUI code talks to a meter on the GUI thread; every Fluke call runs in that panel's `FlukeWorker`. The worker connects with `kind="gui"`, `share=True` (per-op locking, like `ScopeWorker`), `name="FreeScope"`.
- Destructive meter actions ask first: Default setup, Reset, Clear memories (states it wipes saved setups, waveforms and screens), Power off, Load setup.
- Fluke captures save with `client="Fluke 123"`; A/B appear as "A"/"B" wherever a channel is named (settings `"Channel 1 label"`/`"Channel 2 label"`, Plan 1), otherwise "CH1"/"CH2" as today.
- Capture all never overrides another program and never fails as a whole for one instrument (spec 5.7).
- Desk tests never start a real service process (existing `_no_service_process` guard); GUI tests use stub workers or the in-process fake service fixtures.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Meter unplugged or COM6 held elsewhere while its panel is open**: the list dot turns red with the slot's error text, the panel's controls disable with that reason, and nothing hangs the window (Task 2 `test_fluke_panel_disables_on_error_status`).
2. **Fluke in TrendPlot / meter mode** when Capture is pressed: the panel shows the meter's own explanation ("not valid in the meter's present state…"), not a traceback (Task 2 `test_rejection_shown_in_panel`).
3. **Capture all while pytest holds the Hantek**: the Fluke is captured, the Hantek is skipped after the normal wait, the message says why (Task 4 `test_capture_all_skips_held_instrument`).
4. **Closing the window during a Fluke screenshot or capture** (20 s transfers): close waits for or cancels the worker cleanly, the capture in flight is saved or dropped deliberately, no thread outlives the window (Task 2 `test_close_during_fluke_transfer`).
5. **Instrument removed in Add instrument while its panel is selected**: the page is removed, selection moves to the Hantek, its worker is shut down (Task 3 `test_remove_selected_instrument`).

---

### Task 1: Per-instrument status and the `FlukeWorker`

**Files:**
- Modify: `src/freescope/desk/status.py`
- Create: `src/freescope/desk/fluke_worker.py`
- Test: `tests/desk/test_status.py` (add), `tests/desk/test_fluke_worker.py`

**Interfaces:**
- Modify also: `src/freescope/desk/worker.py` — `ScopeWorker` subscribes and polls with `protocol=2` (Plan 2 `fetch_status(..., protocol=2)` / v2 `subscribe`) so `status_changed` carries `instruments`.
- Produces:
  - `def instrument_view(public: dict | None, me_pid: int) -> StatusView` in `status.py` — the same rules as `view()` applied to one `status_v2()["instruments"][id]` dict (`state` "error" → red with its `error` text; holder → amber; else green "Free").
  - `view()` keeps its rules but, given a v2 status, considers only `clients` whose `instrument` is `"hantek"` (or absent) for `settings_locked_by`, so a Fluke share client never locks the Hantek's settings.
  - `class FlukeWorker(QObject)` in `fluke_worker.py`: `__init__(self, instrument_id: str, *, connect: Callable[..., Fluke123] = Fluke123.connect)` (called as `connect(instrument_id, kind="gui", share=True, name="FreeScope")`); `start() -> FlukeWorker` (own `QThread`); `shutdown(timeout_s: float = 30.0) -> None` (finishes the call in flight, closes the link, quits the thread).
  - Signals: `busy(bool)`, `failed(str)` (the exception text; `FlukeRejected` text includes the explanation), `identity(str)`, `settings(dict)` (Plan 1 `settings()`), `readings(dict)`, `captured(object, dict)` (Capture, settings), `screenshot_saved(str)`, `setup_saved(str)`, `clock(object)` (datetime), `done(str)` (name of the finished action).
  - Slots (queued from the GUI): `refresh()` (identity once, then settings + readings + clock), `capture(channels: str, minmax: bool)`, `run_action(name: str)` for `auto, default, arm, trigger, reset, clear-memory, power-on, power-off, keypad-lock, keypad-unlock`, `store_setup(n: int)`, `recall_setup(n: int)`, `save_setup(path: str)`, `load_setup(path: str)`, `save_screenshot(path: str)`, `sync_clock()`, `poll_readings(interval_s: float)` / `stop_polling()` (a `QTimer` on the worker thread; skips a tick while a call is running).
  - Every slot: emit `busy(True)`, call, emit the result signal or `failed`, then `busy(False)`; a failure never kills the thread.

- [ ] **Step 1: Write the failing tests:** `test_instrument_view_states` (error/held/free dicts → red/amber/green and texts), `test_view_ignores_fluke_share_clients` (v2 status with a Fluke share client → `settings_locked_by` None), `test_worker_requests_v2_status`, `test_worker_capture_emits_captured` (worker with `connect=lambda *a, **k: Fluke123.open(None, fake=True)`; `qtbot.waitSignal(worker.captured)`; channels {1, 2}), `test_worker_failure_does_not_stop_thread` (fake roll mode → `failed` contains "present state", then `refresh()` still emits `readings`), `test_worker_shutdown_joins_thread`.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_fluke_worker.py tests/desk/test_status.py -q` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — pass; `python -m pytest tests/desk -q` — pass.
- [ ] **Step 5: Commit** "Desk: per-instrument status view and a FlukeWorker".

### Task 2: Instrument list, Fluke panel, window wiring; remove the Fluke tab

**Files:**
- Create: `src/freescope/desk/instruments_page.py` (`InstrumentList`, `InstrumentsPage`), `src/freescope/desk/fluke_panel.py`
- Modify: `src/freescope/desk/window.py` (`TABS = ("Capture", "Analyse", "Report", "Library")`; Capture tab = `InstrumentsPage`; status bar follows the selected instrument; close drains Fluke workers; shortcuts only on the Hantek page), `src/freescope/desk/help.html` (instrument list, Fluke panel)
- Delete: `src/freescope/desk/fluke_tab.py`
- Test: `tests/desk/test_instruments_page.py`, `tests/desk/test_fluke_panel.py`, `tests/desk/test_window.py` (tab list, Fluke test moves to the panel)

**Interfaces:**
- Consumes: Task 1; Plan 2 `load_instruments`, `MODELS`; `ScopeWorker.status_changed` (status dict with `instruments`).
- Produces:
  - `class InstrumentList(QListWidget)`: first row "All instruments", then one row per `InstrumentConfig` (`"Hantek DSO2D15"`, `"Fluke 123 · COM6"`), a status dot per row from `instrument_view`, last row "+ Add instrument…" (emits `add_requested`). Signal `selected(str)` with `"all"` or an instrument id. `def set_instruments(items: list[InstrumentConfig])`, `def set_status(status: dict | None)`.
  - `class InstrumentsPage(QWidget)`: `__init__(self, capture_tab: CaptureTab, library: Library, make_fluke_worker: Callable[[str], FlukeWorker])`; `list`, `stack`, `bench` (Task 4), `panels: dict[str, QWidget]` (`"hantek"` → the CaptureTab); `def select(self, id: str)`; `def reload(self)` (re-reads the registry, adds/removes Fluke panels, shuts down removed workers); signals `capture_saved(object)`, `message(str)`, `selected(str)`.
  - `class FlukePanel(QWidget)`: `__init__(self, config: InstrumentConfig, worker: FlukeWorker, library: Library)`; left side: identity, decoded settings (read-only form; "Raw setup…" opens a dialog with node ids and hex), live readings (A/B main/sub; TrendPlot max/avg/min with times when present), buttons Capture A / B / A+B with a Min/Max checkbox, Auto set, Arm, Force trigger, a "Meter" menu button (Default setup…, Store setup → 1–10, Recall setup → 1–10, Save setup to file…, Load setup from file…, Screenshot…, Sync clock, Lock keypad / Unlock keypad, Power off…, Power on, Reset…, Clear memories…); right side: a `WaveformView` showing the last capture (Fluke traces have no V/div, so the view uses Fit for them — existing `vdiv > 0` handling). Clock: after `refresh()`, if the meter clock is more than 60 s from the PC, a non-modal bar offers "Sync meter clock". Captures save to the library on a worker-free `QThreadPool` task (as `CaptureTab` does) and emit `capture_saved`.
  - The window's status bar shows `instrument_view` for the selected Fluke, today's `view()` for the Hantek, and a one-line summary on "All instruments".

- [ ] **Step 1: Write the failing tests** (stub `FlukeWorker` exposing the Task 1 signals; real `Fluke123` fake where a full path is needed): `test_tabs_in_order` (`["Capture", "Analyse", "Report", "Library"]`), `test_list_rows_from_registry` (registry with fluke123 COM6 → rows All, Hantek, Fluke 123 · COM6, Add), `test_hantek_page_is_capture_tab` (`page.panels["hantek"] is win.capture_tab`), `test_fluke_capture_enters_library` (replaces the old Fluke tab test: click Capture A+B → `capture_saved`, record client "Fluke 123", channels [1, 2]), `test_fluke_panel_disables_on_error_status`, `test_rejection_shown_in_panel`, `test_destructive_actions_ask_first` (monkeypatched `QMessageBox.question` → No → worker slot not called), `test_clock_offer_when_meter_clock_off`, `test_hantek_shortcuts_only_on_hantek_page`, `test_close_during_fluke_transfer` (stub worker whose capture blocks until released; close the window; `shutdown` called once; no thread alive afterwards).
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — new tests FAIL.
- [ ] **Step 3: Implement**; delete `fluke_tab.py` and its imports.
- [ ] **Step 4: Run** `tests/desk` — pass; `git grep -n "fluke_tab\|FlukeTab"` prints nothing.
- [ ] **Step 5: Commit** "Desk: instrument list and Fluke 123 panel; Fluke tab removed".

### Task 3: Add instrument dialog with Scan

**Files:**
- Create: `src/freescope/desk/add_instrument.py`
- Modify: `src/freescope/desk/instruments_page.py` (opens the dialog; reloads after)
- Test: `tests/desk/test_add_instrument.py`

**Interfaces:**
- Consumes: Plan 2 `MODELS` (addable only), `add_instrument`, `remove_instrument`, `scan()` (skips every configured port itself), op `reload_instruments` (via a short-lived protocol-2 `RemoteTransport` client; when no v2 service runs, the dialog says "Saved; the running service will use it after a restart.").
- Produces: `class AddInstrumentDialog(QDialog)`: `__init__(self, *, scan=registry.scan, list_ports=…)`; model combo (addable models), port combo (current COM ports not already configured), **Scan** (runs `scan` on a `QThreadPool` task, button disabled while running, results listed as "Fluke 123 on COM6 — FLUKE 123;V02.04", double-click or Add fills the form), **Add**, a list of configured instruments with **Remove** (Hantek row has no Remove). After a successful Add/Remove: `reload_instruments`, then `InstrumentsPage.reload()`.

- [ ] **Step 1: Write the failing tests:** `test_add_writes_registry_and_reloads` (registry in tmp via `FREESCOPE_INSTRUMENTS`), `test_scan_results_fill_form` (injected `scan` returning one `Found`), `test_port_combo_excludes_configured_ports`, `test_old_service_message_after_add` (no v2 service → the saved-but-restart message), `test_remove_selected_instrument` (panel removed, selection → hantek, worker `shutdown` called), `test_duplicate_port_refused_with_message`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: Add instrument dialog with Scan".

### Task 4: Bench view, Capture all, grouped records

**Files:**
- Create: `src/freescope/desk/bench_view.py`
- Modify: `src/freescope/desk/library.py` (`CaptureRecord.group: dict | None = None`, read/written in the sidecar as `"group"`; `save_capture(..., group: dict | None = None)`), `src/freescope/desk/library_tab.py` (Group column; grouped records sorted together), `src/freescope/desk/report_tab.py` ("Add whole group" when the picked record has a group)
- Test: `tests/desk/test_bench_view.py`, `tests/desk/test_library.py` (add), `tests/desk/test_report_tab.py` (add)

**Interfaces:**
- Produces:
  - Sidecar group: `{"id": uuid4 hex, "started": ISO time, "instruments": [ids attempted], "skipped": {id: reason}}`; every record of the group carries the same dict except that `skipped` is final only on the last saved record — the bench rewrites earlier sidecars' `skipped` with `Library._update` once all instruments finished (so every record shows the full outcome).
  - `class BenchView(QWidget)`: one lane per connected instrument (name + status dot, key settings text — Hantek from its last settings read, Fluke from `FlukeWorker.settings` — and the latest capture as a small `pg.PlotWidget`), clicking a lane's name emits `selected(id)`; a **Capture all** button.
  - Capture all: for each connected instrument in list order, ask that instrument's worker to capture (Hantek: `ScopeWorker.capture()` with the panel's current settings; Fluke: `capture("AB", minmax=False)`) and wait for its result or failure, up to the Hantek's normal wait (`CaptureTab`'s wait setting) for each; a held/busy/disconnected instrument is recorded in `skipped` with the reason; captures run one after another (a scripted order, not concurrent, so per-instrument capture times are honest — each sidecar keeps its own capture timestamp). The bench emits `capture_saved` for each record and a summary `message` ("Captured Hantek, Fluke 123; skipped …").

- [ ] **Step 1: Write the failing tests:** `test_group_written_and_read_back` (Library), `test_capture_all_saves_one_record_per_instrument` (stub Hantek worker + stub Fluke worker; two records share `group.id`; each has its own `created`), `test_capture_all_skips_held_instrument` (stub Hantek worker that emits `failed("waiting for pytest…")` / times out → record only for the Fluke; every record's `group.skipped` names the Hantek and the reason), `test_library_tab_lists_group_together`, `test_report_add_whole_group`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: All instruments bench view, Capture all, grouped records".

### Task 5: Units, A/B labels and envelopes in plot, Analyse and Report

**Files:**
- Modify: `src/freescope/desk/plot.py`, `src/freescope/desk/analyse_tab.py`, `src/freescope/desk/analyses.py`, `src/freescope/desk/report.py`, `src/freescope/desk/quantities.py` (if a helper is needed)
- Test: `tests/desk/test_plot.py`, `tests/desk/test_analyse_tab.py`, `tests/desk/test_report.py` (add)

**Interfaces:**
- Consumes: Plan 1 `Trace.unit`, `Trace.envelope`, settings `"Channel N label"`.
- Produces: `def channel_label(rec_settings: dict, ch: int) -> str` in `plot.py` ("A"/"B" when labelled, else "CH1"/"CH2"), used by the plot legend/axis titles, Analyse's channel picker and Report headings. Plot: y-axis text uses the trace's unit; an envelope trace draws a filled band between min and max plus the midpoint line. Analyse: level/threshold fields and result columns use the trace unit; tools that need volts (spectrum in dBV/Vrms, the Hantek clipping warning) are disabled for non-V traces with a tooltip saying why; results computed on an envelope trace carry the note "computed on the envelope midpoint". Report: same labels, units and note.

- [ ] **Step 1: Write the failing tests:** `test_plot_uses_a_b_labels_and_unit`, `test_plot_draws_envelope_band`, `test_analyse_disables_dbv_for_amp_trace`, `test_analyse_notes_envelope_midpoint`, `test_report_uses_labels_units_and_note`, and confirm a Hantek capture's plot/report text is unchanged (`test_hantek_labels_unchanged`).
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: units, A/B labels and envelopes in plot, Analyse and Report".

### Task 6: Bench check with the real instruments, screenshots, docs

**Files:**
- Modify: `tools/desk_shots/` (re-shoot the screens that changed), `README.md` (GUI section), `src/freescope/desk/help.html`
- Create: `tests/hardware/test_desk_fluke_hw.py`

- [ ] **Step 1: Hardware GUI test** (`hardware`; offscreen Qt; real service; registry with fluke123 on COM6): open `MainWindow`, select the Fluke, Capture A+B → record saved with channels [1, 2], A's FFT peak at the Hantek generator frequency (set and restored through the service), B ≈ 1 kHz; Capture all → two records with one group id. Run `$env:FREESCOPE_FLUKE_PORT="COM6"; $env:QT_QPA_PLATFORM="offscreen"; python -m pytest -m hardware tests/hardware/test_desk_fluke_hw.py -v` — pass (owner present).
- [ ] **Step 2: Owner walk-through** (real window): the owner tries the instrument list, Fluke panel actions (including Sync clock and a Screenshot), Add instrument → Scan, the bench view and Capture all; fix what they report before the commit.
- [ ] **Step 3: Docs, screenshots, full suite, ruff** — `python -m pytest -q`; `python -m ruff check src tests` — pass.
- [ ] **Step 4: Commit** "Desk: multi-instrument docs and screenshots; bench-checked".
