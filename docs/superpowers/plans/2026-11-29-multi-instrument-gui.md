# Multi-instrument GUI (Plan 3 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** FreeScope's window drives every configured instrument: an instrument list in the Capture tab, a full Fluke 123 panel, an "All instruments" bench view with Capture all (grouped Library records), Add instrument with Scan, per-instrument status and Ask/Override, and unit/channel-label aware plots, Analyse and Report. The separate Fluke 123 tab is removed.

**Architecture:** `MainWindow`'s "Capture" tab becomes an `InstrumentsPage`: a list on the left and a `QStackedWidget` holding the bench view, today's `CaptureTab` (unchanged, still `window.capture_tab`) for the Hantek, and one `FlukePanel` per configured Fluke. Each Fluke panel talks to its meter only through its own `FlukeWorker` on a `QThread` (the pattern of `ScopeWorker`), using Plan 2's `Fluke123.connect(..., kind="gui", share=True)`. `ScopeWorker` keeps emitting `StatusView`s for the Hantek and additionally emits the raw service status, which drives the list and the Fluke panels. Each panel stays the only owner of saving its own captures; Capture all asks the panels, it never saves itself.

**Tech Stack:** PySide6, pyqtgraph, the existing desk modules; Plans 1–2 APIs.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (sections 5.3, 5.7, 5.9 presentation, 6). **Depends on:** Plan 1 (`Fluke123`, `Trace.unit/envelope`, `write_fluke_csv`), Plan 2 (`Fluke123.connect`, `ServiceFlukeLink`, registry, `status_v2`, `reload_instruments`, `scan`, `--fake` service with a simulated `fluke123`).

## Global Constraints

- The Hantek page is today's `CaptureTab` object and behaviour (`window.capture_tab`); `ScopeWorker.status_changed` still carries `StatusView` and `last_view` is unchanged (A1). The window starts on the Hantek page.
- No meter I/O on the GUI thread; every Fluke call runs in that panel's `FlukeWorker`, connected with `kind="gui"`, `share=True`, `name="FreeScope"`.
- Destructive meter actions ask first: Default setup, Reset, Clear memories (states it wipes saved setups, waveforms and screens), Power off, Load setup.
- Fluke captures save with `client="Fluke 123"`; channels are named with Plan 1's `"Channel N label"` settings ("A"/"B"), else "CH1"/"CH2" as today.
- `BENCH_WAIT_S = 5.0` — the same 5 s the Hantek worker uses when connecting — is how long Capture all waits **to acquire** each instrument's lock; once acquired, a capture is never cut short by a timer.
- The bench selection is the sentinel `BENCH = "*bench*"` (registry ids can never contain `*`).
- Desk tests use a temporary registry by default (autouse fixture sets `FREESCOPE_INSTRUMENTS`), never start a real service process (existing guard), and use stub workers or the in-process fake service.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Meter unplugged / COM6 held elsewhere / service restarted** while its panel is open: red dot with the slot's error, a Retry/Refresh that works once the meter is back, no hang, no window restart needed (Task 2 `test_fluke_panel_recovers_after_error`).
2. **Meter in TrendPlot / meter mode** when Capture is pressed: the meter's own explanation is shown, not a traceback (Task 2 `test_rejection_shown_in_panel`).
3. **Capture all while pytest holds the Hantek**: the Fluke is captured, the Hantek is skipped after 5 s waiting for its lock and never captures later, the summary says why (Task 4 `test_capture_all_skips_held_instrument`).
4. **Closing the window or removing an instrument during a 20 s Fluke transfer**: the worker stops within a few seconds, the service finishes the transaction on its own, completed captures are saved, none is saved twice, no thread outlives the window (Task 2 `test_close_during_fluke_transfer`, Task 3 `test_remove_during_transfer`).
5. **Ask/Override while a Fluke is selected**: acts on that Fluke's holder, never on the Hantek's (Task 2 `test_override_targets_selected_instrument`).

---

### Task 1: Service status for every instrument, and the `FlukeWorker`

**Files:**
- Modify: `src/freescope/desk/status.py`, `src/freescope/desk/worker.py`
- Create: `src/freescope/desk/fluke_worker.py`
- Test: `tests/desk/test_status.py` (add), `tests/desk/test_worker.py` (add), `tests/desk/test_fluke_worker.py`, `tests/desk/conftest.py` (autouse temp registry)

**Interfaces:**
- Produces:
  - `ScopeWorker`: subscribes and polls with `protocol=2` when the service supports it (v1 services keep today's behaviour); `status_changed(StatusView)` and `last_view` unchanged; new `service_status = Signal(object)` — the latest raw status dict (v2 with `instruments`, or v1), emitted from polling, subscription events and synchronous reads, deduplicated by dict equality so a Fluke-only change is emitted even when the Hantek `StatusView` is unchanged; `last_service_status` property.
  - `view()` keeps its rules; given a v2 status it considers only `clients` whose `instrument` is `"hantek"` (or absent) for `settings_locked_by`.
  - `def instrument_view(public: dict | None, me_pid: int) -> StatusView` for one `status_v2()["instruments"][id]` dict: `None` (not in the status: service not running, older service, or not yet loaded) → grey-as-red text "Not available"; `retiring` → amber "Being removed"; `state == "error"` → red with `error`, `can_use_scope=True` (any op retries the open: the panel keeps Refresh/Retry enabled); held by another client → amber as `view()`; `state` `"closed"` (idle-closed) or `"open"` with no holder → green "Free".
  - `class FlukeWorker(QObject)` (own `QThread`): `__init__(self, instrument_id: str, *, connect: Callable[..., Fluke123] = Fluke123.connect)`; signals `busy(bool)`, `failed(str)`, `identity(str)`, `settings(dict)`, `setup_block(object)` (Plan 1 `SetupBlock`), `readings(dict)`, `clock(object)`, `captured(object, dict, object)` (Capture, settings, request tag), `capture_skipped(object, str)` (request tag, reason), `screenshot_saved(str)`, `setup_saved(str)`, `done(str)`; slots `refresh()`, `read_setup()`, `capture(channels: str, minmax: bool, tag: object = None, hold_wait_s: float | None = None)` (with `hold_wait_s`: `with meter.hold(wait_s=hold_wait_s):` around the capture — Plan 2's `Fluke123.hold(wait_s)` → `ServiceFlukeLink.hold(wait_s)` → `RemoteTransport.hold(wait_s)`; not granted → `capture_skipped(tag, reason)` and nothing runs later), `run_action(name)`, `store_setup(n)`, `recall_setup(n)`, `save_setup(path)`, `load_setup(path)`, `save_screenshot(path)`, `sync_clock()` (then reads the clock back and emits `clock`), `poll_readings(interval_s)` / `stop_polling()`, `ask_release()`, `override()`. The meter is connected lazily on the first call and reconnected on the next call after a lost connection (service restart). A failure emits `failed` and never ends the thread.
  - `FlukeWorker.shutdown(timeout_s: float = 10.0) -> bool` (GUI thread): stop accepting work; abort any blocked socket call — **including a connect still in progress** — from the GUI thread: the worker connects with Plan 2's cancellable connect (`cancel=self._cancel`, `on_socket=self._track`), so `shutdown` sets the event and closes every tracked socket from discovery, probe and `hello` stages (no lost-connection retry after that), and for an established link calls `ServiceFlukeLink.abort()` (the transport's non-waiting close; the service finishes any transaction itself, Plan 2); then a queued `_cleanup` on the worker thread stops timers, closes the meter and itself calls `thread.quit()`; the GUI thread `wait(timeout_s)`s. Returns whether the thread stopped. Results emitted after `shutdown` began are dropped deliberately. **If it returns False, the owner does not finish closing:** the window keeps itself open (hidden) and retries `shutdown` every second until it returns True, then closes; a removed panel is likewise kept (hidden) until its worker stops.
  - Override like `ScopeWorker`: a granted `override()` is held until the next action finishes or `OVERRIDE_KEEP_S` (the `ScopeWorker` constant) passes, then released (`released` signal). `ask_release()` and `override()` need no meter access (Plan 2: connecting reads nothing), so they work on a cold worker even while someone else holds the meter.
  - Uses Plan 2's `RemoteTransport.hold(wait_s=…)` and cancellable connect; adds (small) `ServiceFlukeLink.abort()`, `.ask_release()`, `.override()`.

- [ ] **Step 1: Write the failing tests:** `test_status_changed_still_carries_statusview`, `test_service_status_emitted_for_fluke_only_change`, `test_hantek_against_v1_service_unchanged` (v1 stub: `service_status` emits a dict without `instruments`; Hantek capture works), `test_view_ignores_fluke_share_clients`, `test_instrument_view_states` (None/retiring/error/held/closed/open), `test_worker_capture_emits_captured` (fake `Fluke123.open(None, fake=True)` connect), `test_worker_hold_wait_skips_without_running` (held slot through the in-process fake service: `capture_skipped` after ~`hold_wait_s`, and after the holder releases no capture happens), `test_worker_failure_does_not_stop_thread`, `test_worker_reconnects_after_service_restart`, `test_shutdown_aborts_blocked_call` (gated in-process service `QP`: `shutdown()` returns True within 5 s; the service's slot is free afterwards), `test_shutdown_during_connect` (parametrized: the service stalls the discovery status request, the v2 probe, or `hello` → `shutdown()` returns True and no retry connection arrives afterwards), `test_cold_worker_hold_wait_bounded` (fresh worker, Fluke held elsewhere: `capture(..., hold_wait_s=0.5)` → `capture_skipped` within ~1 s), `test_cold_worker_override_and_release` (fresh worker, Fluke held elsewhere: `override()` granted without waiting for the meter; released after the next action or `OVERRIDE_KEEP_S`).
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_fluke_worker.py tests/desk/test_status.py tests/desk/test_worker.py -q` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — pass; `python -m pytest tests/desk -q` — pass.
- [ ] **Step 5: Commit** "Desk: per-instrument status, FlukeWorker".

### Task 2: Instrument list, Fluke panel, window wiring; remove the Fluke tab

**Files:**
- Create: `src/freescope/desk/instruments_page.py`, `src/freescope/desk/fluke_panel.py`
- Modify: `src/freescope/desk/window.py`, `src/freescope/desk/demo.py`, `src/freescope/desk/help.html`
- Delete: `src/freescope/desk/fluke_tab.py`
- Test: `tests/desk/test_instruments_page.py`, `tests/desk/test_fluke_panel.py`, `tests/desk/test_window.py`, `tests/desk/test_demo.py` (adjust tests that select `capture_tab` as a top-level tab to go through `InstrumentsPage`)

**Interfaces:**
- Produces:
  - `class InstrumentList(QListWidget)`: rows "All instruments" (`BENCH`), one per `InstrumentConfig`, "+ Add instrument…" (`add_requested`); `selected(str)`; `set_instruments(items)`; `set_status(status: dict | None)` (dots via `instrument_view`; the Hantek row via `view()`).
  - `class InstrumentsPage(QWidget)`: `__init__(self, capture_tab, library, make_fluke_worker: Callable[[str], FlukeWorker])`; `panels: dict[str, QWidget]` (`"hantek"` → the CaptureTab); `select(id)`; `current() -> str`; `visible_plot() -> WaveformView`; `reload()` — re-reads the registry; a Fluke whose id is new gets a panel, one that disappeared **or whose model/port changed** is shut down (Task 1 `shutdown`, panel kept until it returns) and, if changed, rebuilt; selection falls back to `"hantek"`. Signals `capture_saved(object)`, `message(str)`, `selected(str)`.
  - `class FlukePanel(QWidget)`: identity; **Refresh** (queued `refresh()`); decoded settings (read-only form) and **Raw setup…** (queued `read_setup()` → dialog with node ids and hex); live readings (A/B main/sub; TrendPlot max/avg/min with times when present); the meter clock (and a non-modal "Sync meter clock" bar when it is more than 60 s from the PC); Capture A / B / A+B with a Min/Max checkbox; Auto set, Arm, Force trigger; a "Meter" menu (Default setup…, Store setup → 1–10, Recall setup → 1–10, Save setup to file…, Load setup from file…, Screenshot…, Sync clock, Lock / Unlock keypad, Power off…, Power on, Reset…, Clear memories…). After Auto set, Default setup, Recall setup, Load setup and Reset it queues `refresh()`. On `error` status: capture/action controls disabled with the reason, **Refresh** stays enabled (it retries). A `WaveformView` shows the last capture (Fluke traces use Fit). Captures save once, on a `QThreadPool` task, as `CaptureTab` does, and emit `capture_saved`. `request_bench_capture(tag, group: dict) -> None` (Task 4) uses the same save path.
  - `MainWindow`: `TABS = ("Capture", "Analyse", "Report", "Library")`; the status bar shows `view()` on the Hantek page, the selected Fluke's `instrument_view` on a Fluke page, a one-line summary on the bench (Ask/Override hidden there); **Ask** and **Override** go to the selected instrument's worker (`ScopeWorker` or that panel's `FlukeWorker`); Hantek control registration (`register_scope_control`) is driven by the Hantek `StatusView` whatever is selected. Single-key shortcuts and the Capture/Live/Read actions are enabled only while the Hantek page is visible: a helper `_hantek_visible()` replaces every `tabs.currentWidget() is self.capture_tab` check and is re-evaluated on both outer-tab and inner-page changes; Fit / Scope view act on `instruments_page.visible_plot()` (or the Analyse plot). Close: shuts down every `FlukeWorker` (Task 1), then drains saves exactly as today (`_drain` per panel).
  - Demo (`freescope --demo`): its private service also serves a simulated `fluke123` slot, with an isolated registry env, and Add instrument's Scan is disabled in demo mode.

- [ ] **Step 1: Write the failing tests:** `test_tabs_in_order`, `test_starts_on_hantek_page`, `test_list_rows_from_registry`, `test_hantek_page_is_capture_tab`, `test_fluke_capture_enters_library` (replaces the old Fluke tab test: one record, client "Fluke 123", channels [1, 2]), `test_fluke_panel_recovers_after_error` (in-process fake service whose slot's `open_link` fails → `error` status, controls disabled, Refresh enabled; restore `open_link` while the slot still reports `error`; click Refresh → the slot reopens through Refresh itself, readings shown, status free), `test_rejection_shown_in_panel`, `test_destructive_actions_ask_first`, `test_refresh_after_recall`, `test_raw_setup_dialog_reads_block`, `test_clock_shown_and_sync_offer`, `test_override_targets_selected_instrument` (Fluke selected → `FlukeWorker.override` called, `ScopeWorker.override` not), `test_hantek_actions_only_on_hantek_page` (Capture/Live actions disabled on a Fluke page and on another outer tab; enabled again on the Hantek page), `test_fit_acts_on_visible_plot`, `test_reload_rebuilds_changed_panel` (same id, new port → old worker shut down, new panel), `test_close_during_fluke_transfer` (real `FlukeWorker`, gated in-process fake service: close returns within 10 s, the saved-before-close capture is in the Library once, no extra record), `test_demo_captures_simulated_fluke`.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q` — new tests FAIL.
- [ ] **Step 3: Implement**; delete `fluke_tab.py` and its imports.
- [ ] **Step 4: Run** `tests/desk` — pass; `git grep -n "fluke_tab\|FlukeTab" -- src tests` prints nothing.
- [ ] **Step 5: Commit** "Desk: instrument list and Fluke 123 panel; Fluke tab removed".

### Task 3: Add instrument dialog with Scan

**Files:**
- Create: `src/freescope/desk/add_instrument.py`
- Modify: `src/freescope/desk/instruments_page.py`
- Test: `tests/desk/test_add_instrument.py`

**Interfaces:**
- Produces: `class AddInstrumentDialog(QDialog)`: `__init__(self, *, scan=registry.scan, list_ports=…, demo: bool = False)`; model combo (addable models), port combo (current COM ports not already configured), **Scan** (background task; disabled in demo), results "Fluke 123 on COM6 — FLUKE 123;V02.04" (double-click fills the form), **Add**, the configured list with **Remove** (none on the Hantek). Add and Remove each run on a `QThreadPool` task: the registry mutation (it may wait for the registry lock) and then `reload_instruments` through a **non-owning** connection — find the running endpoint (`launch.find_service()`, never starting one), `RemoteTransport.connect(ep, kind="client", share=True, protocol=2, instrument="hantek", name="FreeScope")`, one `reload_instruments`, `bye`. The outcome (or "Saved; the running service will use it after a restart.") is delivered on the GUI thread, then `InstrumentsPage.reload()`.

- [ ] **Step 1: Write the failing tests:** `test_add_writes_registry_and_reloads`, `test_reload_while_hantek_held` (another client holds the Hantek: Add completes in < 2 s and the service reloads), `test_scan_results_fill_form`, `test_port_combo_excludes_configured_ports`, `test_old_service_message_after_add`, `test_remove_selected_instrument` (selection → hantek, worker shut down), `test_remove_during_transfer` (gated transfer: removal completes after the worker stops; no capture saved twice), `test_duplicate_port_refused_with_message`, `test_scan_disabled_in_demo`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: Add instrument dialog with Scan".

### Task 4: Bench view, Capture all, grouped records

**Files:**
- Create: `src/freescope/desk/bench_view.py`
- Modify: `src/freescope/desk/library.py` (`CaptureRecord.group: dict | None`; `save_capture(..., group: dict | None = None)`; group manifests), `src/freescope/desk/capture_tab.py` (`request_bench_capture`), `src/freescope/desk/fluke_panel.py` (`request_bench_capture`), `src/freescope/desk/library_tab.py`, `src/freescope/desk/report_tab.py`
- Test: `tests/desk/test_bench_view.py`, `tests/desk/test_library.py`, `tests/desk/test_library_tab.py`, `tests/desk/test_report_tab.py` (add)

**Interfaces:**
- Produces:
  - Each grouped record's sidecar gets, at its one and only save, `"group": {"id": uuid4 hex, "started": ISO time, "instruments": [ids attempted]}`. The outcome lives in one **group manifest** `<captures_dir>/groups/<id>.json` = `{"id", "started", "finished", "instruments", "captured": {id: npz name}, "skipped": {id: reason}}`, written (atomically, temp + `os.replace`) by the bench when Capture all ends. Records are never rewritten. `Library.group_manifest(group_id) -> dict | None`.
  - `CaptureTab.request_bench_capture(tag, group: dict) -> None`: the normal capture path with the panel's current settings, depth (`request_capture(points)`), name and notes, saved by the tab's own `_on_captured` with `group`; the worker connection waits `BENCH_WAIT_S` for the lock (skipped → no capture later); emits `bench_capture_done(tag, record | None, reason | None)`. `FlukePanel.request_bench_capture(tag, group)` likewise via `FlukeWorker.capture("AB", False, tag, hold_wait_s=BENCH_WAIT_S)`. **Exactly one `bench_capture_done` per request on every path:** saved (record), lock not granted (reason), meter rejection or any capture error (`FlukeWorker` gains `capture_failed(object, str)` carrying the request tag; `CaptureTab` matches its worker's failure to the outstanding bench tag), save failure (the save task's error), user cancel, panel removal or window close (reason "cancelled"). A tag is marked "saving" **the moment its save task is enqueued**; on teardown (panel removal or window close) a saving tag is resolved only from that save's result — the panel, its save task and the completion handler are kept alive (the panel hidden) until the result is delivered, with no time limit on these bench saves (the window's existing timed drain does not apply to them) — and only tags with no save enqueued are resolved "cancelled". The bench writes its manifest only after every tag is resolved, so a saved capture is never listed as skipped.
  - `class BenchView(QWidget)`: one lane per instrument (name + status dot, key settings text, latest capture as a small `pg.PlotWidget`); clicking a lane's name emits `selected(id)`; **Capture all**: for each connected instrument in list order, `request_bench_capture` and wait for that request's `bench_capture_done` (terminal result, no timer around the capture itself); then write the manifest and emit `message("Captured Hantek, Fluke 123; skipped …")`. Cancelled by window close like any capture.
  - Library tab: a **Group** column; default sort key `(group.started or record.created, group.id or "", record.created)` so a group's members sit together even with other captures between them; each row still shows its own capture time; the manifest's skipped list appears in the row tooltip. Report tab: **Add whole group** when the picked record has a group.

- [ ] **Step 1: Write the failing tests:** `test_group_written_once_and_manifest`, `test_capture_all_one_record_per_instrument` (with the real `CaptureTab` and `FlukePanel` wired to stub workers: exactly one `.npz` per successful instrument, shared group id, own timestamps), `test_capture_all_skips_held_instrument` (Hantek lock held: skipped after ~5 s; the manifest names the reason; releasing the holder later does not produce a capture), `test_capture_all_waits_for_slow_capture` (a Fluke capture taking 15 s after acquisition is still recorded), `test_bench_done_exactly_once_on_every_path` (parametrized: saved, not granted, meter rejection, save failure, cancel, panel removed mid-capture, window closed while a save is running, panel removed while a save is queued but not started, a save slower than the window's normal drain timeout → one `bench_capture_done` each, Capture all finishes, and the manifest's captured/skipped lists match the files in the Library), `test_library_tab_keeps_group_together` (an ungrouped capture timestamped between two group members), `test_report_add_whole_group`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: All instruments bench view, Capture all, grouped records".

### Task 5: Units, A/B labels and envelopes in plot, Analyse, Report and pickers

**Files:**
- Modify: `src/freescope/desk/plot.py`, `src/freescope/desk/analyse_tab.py`, `src/freescope/desk/analyses.py`, `src/freescope/desk/report.py`, `src/freescope/desk/report_tab.py`, `src/freescope/desk/library_tab.py`
- Test: `tests/desk/test_plot.py`, `tests/desk/test_analyse_tab.py`, `tests/desk/test_report.py`, `tests/desk/test_library_tab.py` (add)

**Interfaces:**
- Produces: `plot.channel_label(ch, settings)` keeps producing the full axis title (now with the trace's unit and the A/B label when present); new `short_channel_label(ch: int, settings: dict | None) -> str` ("A", "CH1") for legends, pickers (Analyse channel, Report, Library channels column) and headings. Units (from `Trace.unit`) in: plot y axis, cursor ΔV/values, Analyse level/threshold fields **and their parsing** (`qty.parse_typed(text, <selected trace's unit>)` everywhere the code passes `"V"` today), result columns and the histogram axis, Report tables, Report chart axes (`"Volts (V)"` / `"CH1 (V)"` titles become `"<unit name> (<unit>)"` / `"<label> (<unit>)"`; V traces keep today's text), and its per-channel CSV export (header stays `time_s,volts` for V traces — A1 — and is `time_s,value_<unit>` otherwise). Envelopes: plot draws a filled min–max band plus the midpoint; **Fit uses the band's min and max**, not the midpoint; Analyse/Report note "computed on the envelope midpoint". Volts-only tools (spectrum in dBV/Vrms, the Hantek clipping warning) are disabled for non-V traces with a tooltip.

- [ ] **Step 1: Write the failing tests:** `test_plot_axis_label_and_unit`, `test_plot_envelope_band_and_fit_to_bounds` (band ±5 V around a 0 V midpoint → Fit range ≥ ±5 V), `test_cursor_values_use_unit`, `test_analyse_mixed_units` (A in V and B in A: fields and results labelled per channel), `test_analyse_disables_dbv_for_amp_trace`, `test_analyse_notes_envelope_midpoint`, `test_report_labels_units_csv_header`, `test_analyse_level_parsed_in_trace_unit` (A trace: "2 A" accepted, "2 V" refused), `test_report_chart_axes_use_unit` (waveform and histogram chart axis titles for an A trace), `test_pickers_show_a_b`, `test_hantek_text_unchanged` (a Hantek capture's plot titles, Report text and CSV header identical to before).
- [ ] **Step 2–4:** Run — FAIL; implement; run `tests/desk` — pass.
- [ ] **Step 5: Commit** "Desk: units, A/B labels and envelopes in plot, Analyse, Report and pickers".

### Task 6: Bench check with the real instruments, screenshots, docs

**Files:**
- Modify: `tools/desk_shots/` (re-shoot the changed screens), `README.md`, `src/freescope/desk/help.html`
- Create: `tests/hardware/test_desk_fluke_hw.py`

- [ ] **Step 1: Hardware GUI test** (`hardware`; offscreen Qt; real service; registry with fluke123 on COM6): select the Fluke, Capture A+B → one record, channels [1, 2], A's FFT peak at the Hantek generator frequency (set and restored), B ≈ 1 kHz; Capture all → one record per instrument, one group manifest. Run `$env:FREESCOPE_FLUKE_PORT="COM6"; $env:QT_QPA_PLATFORM="offscreen"; python -m pytest -m hardware tests/hardware/test_desk_fluke_hw.py -v` — pass (owner present).
- [ ] **Step 2: Owner walk-through** in the real window: instrument list, Fluke panel (Refresh, Sync clock, Screenshot, a setup save/load), Add instrument → Scan, bench view, Capture all, Ask/Override with a CLI holding the Fluke; fix what they report.
- [ ] **Step 3: Docs, screenshots, full suite, ruff** — pass.
- [ ] **Step 4: Commit** "Desk: multi-instrument docs and screenshots; bench-checked".
