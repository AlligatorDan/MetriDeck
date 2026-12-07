# Scope Desk GUI Consistency Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every instrument page in Scope Desk (Hantek DSO2D15, Fluke 123, Fluke 190 Series II, Fluke 199C) look and work the same way wherever the hardware allows.

**Architecture:** One parameterised `FlukePanel` stays. It gains the Hantek's capture-bar pattern (blue primary Capture above the plot, Name + notes, a status row) and a shared header pattern. `WaveformView` learns channel names before a capture and handles four channels (colours, fitting, axis label). Small wording/order fixes land across status, bench, Library, Report and the sidebar. Saving a capture no longer pulls Analyse away from a record the person picked.

**Tech Stack:** Python 3.10, PySide6 6.11, pyqtgraph, pytest + pytest-qt.

**Spec:** `.superpowers/council-gui-2026-12-06/consolidated.md` (council findings A1–A10, B1–B2, C1–C5, D1; owner chose A+B+C+D1). Screenshots of today's state: `.superpowers/council-gui-2026-12-06/shots/`.

## Global Constraints

- Repo: `C:\Users\Patri\OneDrive\Documents\Scope Desk Public Snapshot`, branch `feat/gui-consistency` from `main` 4ca17c4. Never push. Never stage `docs/beta-release-notes.md`.
- Commit with `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit -F <msgfile> -- <paths>`; message ends with exactly `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Files UTF-8 without BOM, LF line endings. No PowerShell Set-Content/Out-File.
- Tests: `QT_QPA_PLATFORM=offscreen`; one pytest process at a time; never touch a real serial port, the real Hantek or service, `%APPDATA%\freescope`, `%LOCALAPPDATA%\freescope` or `Documents\FreeScope`; never `monkeypatch.undo()`. Do not launch the Desk, service or CLI by hand.
- **199C safety is untouchable:** readings/settings pause while a TrendPlot records, `Download recording` stays enabled on a 199C and asks consent, no new QM/QW/QS/QP is sent while recording except through the existing guarded paths. Any new meter traffic for a 199C goes through `meter.readings_with_sources()`/`readings()` which are already guarded.
- Fluke settings stay read-only. Native channel names stay (CH1/CH2 on the Hantek, A–D on Flukes, R1–Rn for slots). No Live mode for Flukes. No new analysis features.
- Future features the design must not block (do not build them): a separate Meter tab (multimeter readings, manual logging, tagging) and a full math suite on every waveform view. So channel names in `WaveformView` are a generic `{channel number: name}` map, and reading labels/units come from one helper in `quantities.py`.
- Existing public attribute names on `FlukePanel` that tests use (`capture_buttons`, `capture_a_button`, `capture_b_button`, `capture_ab_button`, `minmax_check`, `trend_log_button`, `clock_button`, `sync_clock_button`, `refresh_button`, `status_label`, `identity_label`, `view`, `settings_table`, `readings_table`, `clock_label`) keep existing; an alias is fine where two merge.
- Each task: run its own test file(s) plus `tests/desk/test_fluke_panel.py tests/desk/test_fluke190_panel.py tests/desk/test_fluke_199c.py` when it touches `fluke_panel.py`. Update existing assertions that pinned the old wording, and say which ones in the report.

## Review Focus

1. A Fluke 199C whose TrendPlot is recording: no new control (Space shortcut, header refresh, readings units) sends a query that the existing pause path would not have sent. Expected: readings paused text shown, no extra traffic. Pinned in Task 7 (`test_199c_recording_reads_no_sources`) and Task 6 (`test_space_on_199c_panel_uses_guarded_capture`).
2. A Fluke 190 4-channel capture with C/D larger than A: Fit signals shows all of them. Pinned in Task 3 (`test_fit_includes_c_and_d`).
3. Two captures saved while the person has a specific Library record open in Analyse: the open record stays. Pinned in Task 8.
4. Name field edited, then capture fails: the typed name is kept (not counted up). Pinned in Task 4 (`test_failed_capture_keeps_typed_name`).
5. A meter with no decoded setup (190) on the All instruments page: lane says it is not decoded, not "settings not read". Pinned in Task 1 (`test_bench_summary_undecoded`).

---

### Task 1: Fluke panel small fixes (A1, A3, A5, A6, A10)

**Files:**
- Modify: `src/freescope/desk/fluke_panel.py` (clock buttons ~245–264 and layout ~279–303; `_build_meter_menu` ~447; `_paintable` ~548; `bench_summary` ~641; `_clock_off` ~55; `_number`/`_reading` ~44–52; `_RawSetup` ~1072; settings heading ~205)
- Test: `tests/desk/test_fluke_panel.py`, `tests/desk/test_fluke190_panel.py`, `tests/desk/test_fluke_199c.py`

**Interfaces:**
- Produces: `FlukePanel.clock_button` and `FlukePanel.sync_clock_button` are the **same** `QPushButton` (text `"Sync clock"`), placed in a row with `clock_label`; `FlukePanel.bench_summary() -> str`; `_RawSetup(parent, text, title: str)`.

- [ ] **Step 1: Write failing tests**

```python
def test_one_clock_button(panel_123):            # use the file's existing 123-panel fixture
    assert panel_123.clock_button is panel_123.sync_clock_button
    assert panel_123.clock_button.text() == "Sync clock"
    texts = [b.text() for b in panel_123.findChildren(QPushButton)]
    assert texts.count("Sync clock") == 1 and "Sync meter clock" not in texts

def test_clock_button_marked_when_off(panel_123):   # emphasised (amber style) only when > CLOCK_OFF_S off
    panel_123._on_clock(datetime.now() - timedelta(hours=3))
    assert "color" in panel_123.clock_button.styleSheet()
    panel_123._on_clock(datetime.now())
    assert panel_123.clock_button.styleSheet() == ""

def test_clock_off_words():
    now = datetime.now()
    assert _clock_off(now - timedelta(hours=3)) == "3.0 hours"
    assert _clock_off(now - timedelta(days=5)) == "5 days"
    assert _clock_off(now - timedelta(days=4000)) == "11.0 years"

def test_missing_reading_is_en_dash():
    assert _reading(None, None) == "–" and _number(None) == "–"

def test_register_wording_follows_profile(panel_199c):       # 15 registers
    tip = panel_199c.meter_button.toolTip()
    assert "15 setup registers" in tip
    # 123 keeps 10; clear-memories prompt text built from the same count

def test_raw_setup_title_names_meter(panel_199c):
    panel_199c._on_setup_block(SimpleNamespace(raw=b"\x00", text="", nodes=()))
    assert panel_199c._raw_dialog.windowTitle() == "Fluke 199C setup, as the meter sent it"

def test_bench_summary_prefers_timebase_and_ranges(panel_123):
    panel_123._on_settings({"A": "on", "A coupling": "DC", "A range": "500 mV/div", "B range": "2 V/div",
                            "Timebase": "500 µs/div", "Trigger source": "A"})
    assert panel_123.bench_summary() == "Timebase 500 µs/div  A range 500 mV/div  B range 2 V/div  Trigger source A"

def test_bench_summary_undecoded(panel_190):
    assert panel_190.bench_summary() == "settings not decoded for this meter"

def test_undecoded_settings_table_hidden(panel_190):
    assert panel_190.settings_table.isHidden()
    assert "Raw setup" in panel_190.settings_heading.text()
```

- [ ] **Step 2: Run them; expect failures** — `python -m pytest tests/desk/test_fluke_panel.py tests/desk/test_fluke190_panel.py tests/desk/test_fluke_199c.py -q`

- [ ] **Step 3: Implement**
  - One `"Sync clock"` button in a row beside `clock_label` (always visible; enabled by `_paint_controls` like other actions). `sync_clock_button = clock_button`. Delete `clock_sync_bar`. `_paint_clock` sets `colours.style("amber", dark)` on the button when off, `""` otherwise. Remove it from the action grid and drop its duplicate entry in `_paintable`. The action grid becomes 8 buttons: row 0 Auto set / Arm / Force trigger; row 1 Screenshot… / Lock keypad / Meter; row 2 Save setup… / Load setup… (Raw setup… stays beside Refresh).
  - `_clock_off`: `< 5400 s` minutes (unchanged); `< 48 h` → `f"{h:.1f} hours"`; `< 730 days` → `f"{d:.0f} days"`; else `f"{d/365.25:.1f} years"`.
  - `_number`/`_reading` missing value → `"–"` (U+2013).
  - Register count text: `n = len(self._store_registers())`; tooltip `f"Default setup, the meter's {n} setup registers, power off and resets"`; clear prompt `f"... This wipes its {n} saved setups, ..."`.
  - `_RawSetup.__init__(self, parent, text, title)`; caller passes `f"{self.display} setup, as the meter sent it"`.
  - `bench_summary`: if `not self.model.decodable_setup` return `"settings not decoded for this meter"`; else take keys in order `("Timebase", "A range", "B range", "C range", "D range", "Trigger source")` that are present, formatted `"{name} {value}"` joined by two spaces; if none present fall back to the first four rows (today's behaviour).
  - Undecoded setup: `settings_table.hide()`, heading text `"Settings: not decoded for this meter (Raw setup… shows the meter's own bytes)"`, and put a stretch where the table was so the readings sit under it.

- [ ] **Step 4: Run the three Fluke panel files plus `tests/desk/test_bench_view.py`; expect PASS** (update old assertions on "Sync meter clock", "-", "10 setup registers", bench summary text).

- [ ] **Step 5: Commit** `fluke_panel.py` + changed tests: "Fluke panel: one clock button, meter-named raw setup, register counts, bench summary, undecoded settings".

---

### Task 2: Wording and order across the desk (A4, A7, A8, A9)

**Files:**
- Modify: `src/freescope/desk/status.py:51`, `src/freescope/desk/window.py` (`_shown_status` ~636), `src/freescope/desk/instruments_page.py` (LIST_WIDTH, item tooltips, new `ordered_ids`), `src/freescope/desk/library_tab.py` (`_timebase` ~55, header ~22), `src/freescope/desk/report.py` (SECTIONS ~19–31, chart title ~570), `src/freescope/desk/help.html` if it quotes the changed words
- Test: `tests/desk/test_status.py`, `tests/desk/test_window.py`, `tests/desk/test_instruments_page.py`, `tests/desk/test_library_tab.py`, `tests/desk/test_report.py`, `tests/desk/test_capture_tab.py`, `tests/desk/test_worker.py`

**Interfaces:**
- Produces: `InstrumentsPage.ordered_ids() -> list[str]` (the sidebar's instrument ids top to bottom, Hantek first, no bench/add rows); `library_tab._timebase(settings: dict) -> float | None` (seconds per division).

- [ ] **Step 1: Failing tests**

```python
def test_hantek_free_reads_free():
    assert status.view({"holder": None, "usb": "ok", "clients": []}, 1).text == "Free"

def test_bench_status_follows_sidebar_order(window_with_meters):   # 123, 199C, 190 added in that order
    text = window_with_meters._shown_status().text            # with the bench selected
    assert text.index("Fluke 199C") < text.index("Fluke 190")

def test_timebase_from_fluke_setting():
    assert _timebase({"Timebase": "500 µs/div"}) == pytest.approx(500e-6)
    assert _timebase({"Timebase": "2 ms/div"}) == pytest.approx(2e-3)
    assert _timebase({":TIMebase:SCALe": "0.005"}) == pytest.approx(0.005)
    assert _timebase({"Timebase": "garbage"}) is None

def test_report_section_wording():
    assert SECTIONS["waveform_overlay"][0] == "All channels in one chart"
    assert SECTIONS["setup"][0] == "Instrument setup (inputs, timebase, trigger)"
    assert SECTIONS["generator"][0] == "Generator settings (Hantek only)"

def test_sidebar_fits_long_names(page):
    assert LIST_WIDTH >= 205
    # every instrument row's tooltip is its full display text
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - `status.view`: `"Scope free"` → `FREE`. Update every test/source string that expects "Scope free" (grep `tests/` and `src/`; `help.html` too).
  - `InstrumentsPage.ordered_ids()` from the list widget's rows. `_shown_status` iterates `ordered_ids()` instead of `sorted(panels.items())`.
  - `LIST_WIDTH = 205`; each instrument item `setToolTip(item.text())`.
  - `_timebase`: Hantek key first; else parse Fluke `"Timebase"` with regex `^\s*([0-9.]+)\s*([pnuµm]?)s/div\s*$` (prefix factors p 1e-12, n 1e-9, u/µ 1e-6, m 1e-3, none 1). Column header `"Panel timebase"` → `"Timebase"`.
  - Report: the three SECTIONS labels above; the overlay chart title `"Both channels"` → `"All channels"`; worksheet heading `"Scope setup"` → `"Instrument setup"`.
- [ ] **Step 4: Run the listed test files; expect PASS.**
- [ ] **Step 5: Commit** "Desk wording: Free everywhere, status bar in sidebar order, Fluke timebase in Library, report labels, sidebar width".

---

### Task 3: WaveformView channel names and four channels (A2, B1, B2, C2-title)

**Files:**
- Modify: `src/freescope/desk/colours.py` (`_COLOURS`, `trace_colours`), `src/freescope/desk/swatch.py` (`channels_icon`), `src/freescope/desk/library_tab.py:251` (icon size), `src/freescope/desk/plot.py` (`WaveformView.__init__` diff button ~739, `_style_channel_buttons` ~873, `_diff_label` ~897, `_scale_vertical` ~1255, `_label_axes`, `capture_title` ~583), `src/freescope/desk/fluke_panel.py` (call `set_channel_names` in `__init__`)
- Test: `tests/desk/test_colours.py`, `tests/desk/test_swatch.py`, `tests/desk/test_plot.py`, `tests/desk/test_fluke190_panel.py`

**Interfaces:**
- Produces: `WaveformView.set_channel_names(names: dict[int, str]) -> None` (names used wherever a capture's settings do not name a channel; Hantek default `{1: "CH1", 2: "CH2"}`); `swatch.channel_slots(chs: list[int], dark: bool) -> list[str | None]` (2 slots when every channel ≤ 2, else 4; each channel in slot `ch-1`); `colours.trace_colours(dark) -> dict[int, str]` with keys 1–4; `capture_title(name, cap, settings)` always ends with the local timestamp.

- [ ] **Step 1: Failing tests**

```python
def test_four_trace_colours_distinct():
    for dark in (True, False):
        c = trace_colours(dark)
        assert set(c) == {1, 2, 3, 4} and len(set(c.values())) == 4 and GREY not in c.values()

def test_channel_slots():
    assert channel_slots([1, 2], True) == [trace(1, True), trace(2, True)]
    assert channel_slots([1, 2, 3, 4], True) == [trace(n, True) for n in (1, 2, 3, 4)]
    assert channel_slots([2], True) == [None, trace(2, True)]

def test_empty_meter_plot_names_inputs(qtbot):
    v = WaveformView(); qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    assert v.diff_button.text() == "A − B"

def test_fit_includes_c_and_d(qtbot):          # A ±1 V, C ±5 V on a 4-channel capture, Fit signals on
    ...                                           # build Capture with traces 1..4, show, fit()
    lo, hi = v._views[1].viewRange()[1]
    assert lo <= -5 and hi >= 5

def test_left_axis_names_shared_channels(qtbot):   # visible 1, 3, 4 → left axis label starts "A, C, D (V)"
    ...

def test_title_has_timestamp_for_hantek():
    cap = Capture({1: Trace(1, np.zeros(10), 1e6, 1.0, 0.0)}, True)
    assert capture_title("Capture 1", cap, {}).endswith(f"{cap.timestamp.astimezone():%Y-%m-%d %H:%M:%S}")
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - `colours._COLOURS["ch3"] = (("#5fd38d", "#1d8a4c"), ("#5fd38d", "#17703d"))`, `["ch4"] = (("#ff8c69", "#c2502b"), ("#ff8c69", "#a3411f"))`; `trace_colours` returns 1–4. `plot.CH_COLOURS` follows automatically.
  - `_style_channel_buttons`: text colour from `colours.text(ch, dark)` for any channel with a colour (drop the `ch in (1, 2)` gate).
  - `WaveformView._channel_names: dict[int, str]` default `{1: "CH1", 2: "CH2"}`; `set_channel_names` replaces it, then re-labels the diff button and axes. `_diff_label` uses `short_channel_label(...)` when the settings name the channel, else `self._channel_names.get(ch, f"CH{ch}")`. Initial diff button text comes from `_diff_label(False)`.
  - `_scale_vertical` (fitted branch, left axis): also add envelopes of every visible channel `ch > 2` (they live on `_views[1]`). `_label_axes`: the left axis label lists every visible channel drawn on the left view, e.g. `"A, C, D (V)"`, followed by today's `· V/div · coupling` bits only when it is channel 1 alone.
  - `channel_slots` + `channels_icon` uses it; Library icon size `QSize(48, 10)` when any row has 4 slots (simplest: always 48×10).
  - `capture_title`: append `_local_timestamp(cap)` for every capture; keep `cap.freshness_label` (Hantek, not fresh) before it.
  - `FlukePanel.__init__`: `self.view.set_channel_names({n: letter for n, letter in enumerate(self._inputs, start=1)})`.
- [ ] **Step 4: Run listed tests + `tests/desk/test_library_tab.py tests/desk/test_capture_tab.py tests/desk/test_analyse_tab.py`; expect PASS** (titles pinned in tests will need the timestamp).
- [ ] **Step 5: Commit** "Plot: channel names before a capture, four channel colours, C/D fitted and named, one title format".

---

### Task 4: Fluke capture bar above the plot with Name and notes (C1, C2)

**Files:**
- Create: `src/freescope/desk/capture_bar.py`
- Modify: `src/freescope/desk/fluke_panel.py` (layout ~268–303, `capture` ~572, `_on_captured` ~846, `_on_saved` ~931), `src/freescope/desk/capture_tab.py` (move `next_name` + `DEFAULT_NAME` import source; keep re-export)
- Test: `tests/desk/test_capture_bar.py` (new), `tests/desk/test_fluke_panel.py`, `tests/desk/test_fluke190_panel.py`, `tests/desk/test_fluke_199c.py`

**Interfaces:**
- Produces (in `capture_bar.py`): `next_name(name: str) -> str` (moved verbatim from `capture_tab.py`, which re-imports it); `class CaptureMeta(QWidget)` with attributes `name_edit: QLineEdit`, `notes_edit: QLineEdit` (placeholder `"notes (optional)"`, same tooltips as the Hantek's), methods `take() -> tuple[str, str]` (stripped name — default if blank — and notes) and `advance(saved_name: str) -> None` (sets `next_name(saved_name)` only if the field still shows the name that was taken). `FlukePanel.primary_capture_button: QPushButton` (the combined `A+B` / `A+B+C+D` button), `FlukePanel.meta: CaptureMeta`.

- [ ] **Step 1: Failing tests**

```python
def test_next_name_moved():
    assert capture_bar.next_name("Capture 1") == "Capture 2"
    assert capture_tab.next_name is capture_bar.next_name

def test_meta_take_and_advance(qtbot):
    m = CaptureMeta("Fluke 123 1"); qtbot.addWidget(m)
    assert m.take() == ("Fluke 123 1", "")
    m.advance("Fluke 123 1"); assert m.name_edit.text() == "Fluke 123 2"

def test_capture_bar_above_plot(panel_123):      # the bar and the plot share the right-hand column
    right = panel_123.view.parentWidget()
    assert panel_123.primary_capture_button.parentWidget() is not panel_123.scroll.widget()
    assert panel_123.primary_capture_button.text() == "Capture A+B"
    assert "1f6fbf" in panel_123.primary_capture_button.styleSheet().lower()   # CAPTURE_FILL

def test_fluke_capture_uses_typed_name_and_notes(panel_123, fake_capture):
    panel_123.meta.name_edit.setText("Bench run 7"); panel_123.meta.notes_edit.setText("probe x10")
    panel_123.capture("A+B")
    # deliver the capture through the worker signal; wait for capture_saved
    assert record.name == "Bench run 7" and record.notes == "probe x10"
    assert panel_123.meta.name_edit.text() == "Bench run 8"

def test_name_snapshot_at_request(panel_123):   # editing the field after Capture does not rename that capture

def test_failed_capture_keeps_typed_name(panel_123):
    panel_123.meta.name_edit.setText("Keep me"); panel_123.capture("A+B")
    panel_123._on_capture_failed(tag, "refused")
    assert panel_123.meta.name_edit.text() == "Keep me"

def test_bench_capture_name_unchanged(panel_123):  # Capture all still saves "Fluke 123 A+B" (today's name)
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - `capture_bar.py`: `next_name`, `DEFAULT_NAME` re-export from where it lives now (keep `capture_tab.DEFAULT_NAME` working), `CaptureMeta(default_name: str)`.
  - Fluke right-hand column = `QVBoxLayout`: bar widget then `self.view` (stretch 1), mirroring `capture_tab.py:524–527`. Bar row 1: `primary_capture_button` (styled `capture_style(dark)`, min width 110; restyle in `apply_theme`), then the single-input buttons in input order, then `minmax_check` (if shown), stretch, `trend_log_button`. Row 2: `"Name"` label + `meta`. The left column loses the capture grid.
  - Default name `f"{self.display} 1"`.
  - `capture()` snapshots `meta.take()` into `_pending[tag]` (extend the tuple: `(label, group, captures_dir, name, notes)`; bench requests store `None, None`). `_on_captured`: name/notes from the snapshot when present, else today's `f"{display} {label}"` and `""`. `_on_saved`: on success for a non-bench save call `meta.advance(record.name)`.
  - The splitter's default left width no longer depends on five capture buttons: `controls_w = max(box.sizeHint().width() + scrollbar + 8, 320)` is kept but must come out ≤ 360 for every model (test it for the 190).
- [ ] **Step 4: Run new + three Fluke panel files + `tests/desk/test_bench_view.py tests/desk/test_instruments_page.py`; expect PASS.**
- [ ] **Step 5: Commit** "Fluke panels: capture bar above the plot, blue primary capture, Name and notes".

---

### Task 5: Fluke status row and header (C3, C4)

**Files:**
- Modify: `src/freescope/desk/fluke_panel.py` (`_on_busy`, `_paint_status`, `_on_settings`, `_on_readings`, header row ~276), `src/freescope/desk/capture_bar.py` (add `StatusRow`)
- Test: `tests/desk/test_capture_bar.py`, `tests/desk/test_fluke_panel.py`, `tests/desk/test_fluke_199c.py`

**Interfaces:**
- Consumes: Task 4's bar.
- Produces: `capture_bar.StatusRow(QWidget)` fixed height `STATUS_HEIGHT` (move the constant from `capture_tab.py` into `capture_bar.py` and import it back in `capture_tab.py`, as with `next_name`: `capture_bar` must never import `capture_tab`) with `show_busy(text: str)`, `show_error(text: str)`, `clear()`; attributes `label: QLabel`, `progress: QProgressBar` (range 0,0 when busy). `FlukePanel.status_row: StatusRow`; `FlukePanel.read_at_label: QLabel`.

- [ ] **Step 1: Failing tests**

```python
def test_status_row_busy_and_clear(qtbot):
    r = StatusRow(); qtbot.addWidget(r); r.show()
    r.show_busy("Capturing…"); assert r.progress.isVisible() and r.label.text() == "Capturing…"
    r.clear(); assert not r.progress.isVisible() and r.label.text() == ""

def test_fluke_busy_shows_capturing(panel_123):
    panel_123.capture("A+B"); panel_123._on_busy(True)
    assert panel_123.status_row.label.text() == "Capturing…"

def test_fluke_busy_other_work_says_working(panel_123):
    panel_123._on_busy(True); assert panel_123.status_row.label.text() == "Working…"

def test_fluke_saving_says_saving(panel_123):   # after _on_captured, before _on_saved
    ...; assert panel_123.status_row.label.text() == "Saving capture…"

def test_failure_in_status_row(panel_123):
    panel_123._on_failed("meter refused"); assert "meter refused" in panel_123.status_row.label.text()

def test_read_at_shown_after_settings(panel_123):
    panel_123._on_settings({"A": "on"})
    assert panel_123.read_at_label.text().startswith("Read from the meter at ")

def test_free_not_repeated_in_panel(panel_123):
    panel_123.set_status({"state": "ok"}, 1)
    assert panel_123.status_label.isHidden()          # green "Free" lives in the status bar only

def test_in_use_still_shown(panel_123):
    panel_123.set_status({"state": "ok", "holder": {"pid": 99, "kind": "cli", "name": "dso"}}, 1)
    assert not panel_123.status_label.isHidden()
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - `StatusRow` in `capture_bar.py`. Fluke bar row 3 = `status_row`. Text: pending tag that is not the bench tag and busy → `"Capturing…"`; `_saving` non-empty → `"Saving capture…"`; busy otherwise → `"Working…"`; `_failure` → `show_error(_failure)` (red via `colours.style("red", dark)`); else `clear()`. Repaint from `_paint_controls` (already called on every state change).
  - Header row (where Refresh / Raw setup… are): `read_at_label` left, then Refresh, Raw setup…, matching the Hantek's "Settings read from the scope at HH:MM:SS. [Read settings]" row. Text `"Read from the meter at HH:MM:SS"` set in `_on_settings` and `_on_readings` (whichever is later); `"Not read yet"` initially. Paused states keep their own labels.
  - `_paint_status`: hide `status_label` when there is no failure and the view is green; show it otherwise (amber in-use, red error) as today.
- [ ] **Step 4: Run; expect PASS** (three Fluke files + `test_capture_bar.py` + `test_instruments_page.py`).
- [ ] **Step 5: Commit** "Fluke panels: status row with busy/saving/error, read-at header, no duplicate Free".

---

### Task 6: Shortcuts follow the visible instrument (C1)

**Files:**
- Modify: `src/freescope/desk/window.py` (`_build_menu` ~383–395, `_update_hantek_actions`, `show_shortcuts` ~485, `_on_instrument_changed`)
- Test: `tests/desk/test_window.py`, `tests/desk/test_fluke_199c.py`

**Interfaces:**
- Consumes: `FlukePanel.primary_capture_button`, `FlukePanel.refresh_button` (Task 4/5), `MainWindow._meter_panel()`.

- [ ] **Step 1: Failing tests**

```python
def test_space_captures_on_meter_page(window_with_123):   # select the 123 panel, trigger the Capture action
    win.capture_action.trigger(); assert panel._pending      # the panel asked its worker
    # the Hantek worker received nothing

def test_space_does_nothing_on_bench(window_with_123):     # bench selected: action disabled

def test_ctrl_shift_r_refreshes_meter(window_with_123):     # Read settings action → panel.refresh()

def test_l_stays_hantek_only(window_with_123):              # Live action disabled on a meter page

def test_space_on_199c_panel_uses_guarded_capture(window_with_199c):
    # Space emits the same _ask_capture the button does (no direct meter call from the window)
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - Keep three `QAction`s, expose them as `self.capture_action`, `self.live_action`, `self.read_action`. Capture: Hantek visible → today's lambda; meter panel visible → `primary_capture_button.isEnabled() and .click()`. Read: Hantek → `read_button`; meter → `refresh_button.click()`. Live: Hantek only.
  - `_update_hantek_actions` → `_update_instrument_actions`: capture/read enabled when Hantek or a meter panel is showing on the Capture tab; live only for Hantek. Status tips: "Take one capture of the instrument shown", "Read the shown instrument's settings again".
  - `show_shortcuts` text: "Space and Ctrl+Shift+R act on the instrument page that is showing; L (Live) is the Hantek's only. Nothing starts from the All instruments page."
  - The bench view keeps no shortcut (Capture all stays a click).
- [ ] **Step 4: Run `tests/desk/test_window.py` + three Fluke files; expect PASS.**
- [ ] **Step 5: Commit** "Shortcuts: Space and Ctrl+Shift+R act on the instrument shown".

---

### Task 7: Readings with source and unit, one label helper (C5)

**Files:**
- Modify: `src/freescope/desk/quantities.py` (new helper), `src/freescope/desk/fluke_worker.py` (`_read_numbers` ~644, new signal), `src/freescope/desk/fluke_panel.py` (`_on_readings`, readings table), `src/freescope/desk/log_tab.py` (`set_instruments` ~229)
- Test: `tests/desk/test_quantities.py`, `tests/desk/test_fluke_worker.py`, `tests/desk/test_fluke_panel.py`, `tests/desk/test_fluke190_panel.py`, `tests/desk/test_fluke_199c.py`, `tests/desk/test_log_tab.py`

**Interfaces:**
- Produces: `quantities.reading_label(name: str) -> str` (`"A.main"` → `"A Main"`, `"A.max_time"` → `"A Maximum time"`, `"R1"` → `"R1"`; names from `fluke_panel.READINGS`); `quantities.reading_text(value: float | None, unit: str | None) -> str` (`"–"` for None, `f"{value:g} {unit}"` or `f"{value:g}"`); `FlukeWorker.reading_info = Signal(dict)` emitting `{name: (source: str, unit: str | None)}` for slot-named meters only.

- [ ] **Step 1: Failing tests**

```python
def test_reading_label():
    assert reading_label("A.main") == "A Main" and reading_label("B.avg") == "B Average"
    assert reading_label("R2") == "R2"

def test_reading_text():
    assert reading_text(None, "V") == "–" and reading_text(0.699, "V") == "0.699 V" and reading_text(3.0, None) == "3"

def test_slot_meter_emits_sources(worker_190_sim):     # sim190: readings_with_sources used, reading_info emitted
    ...; assert info["R1"][0] == "A"

def test_199c_recording_reads_no_sources(worker_199c_recording):
    # IS says recording: readings_paused emitted, reading_info NOT emitted, no QM on the fake port
    ...

def test_slot_panel_shows_source_and_unit(panel_199c):
    panel_199c._on_reading_info({"R1": ("A", "V"), "R2": ("B", "Hz")})
    panel_199c._on_readings({"R1": 0.699, "R2": 1000.0})
    assert panel_199c.reading_values() == {"R1": "0.699 V", "R2": "1000 Hz"}
    assert panel_199c.readings_table.item(0, 0).text() == "R1 · A"

def test_log_tab_headers_and_labels(log_tab):
    log_tab.set_instruments([("fluke123", "fluke123")])
    # header text "Fluke 123", checkbox text "A Main"; the checked key stays "fluke123:A.main"

def test_log_tab_two_same_models_keep_ids(log_tab):
    log_tab.set_instruments([("bench-a", "fluke123"), ("bench-b", "fluke123")])
    # headers "Fluke 123 (bench-a)" and "Fluke 123 (bench-b)"
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement**
  - Worker `_read_numbers`: keep the 199C recording check first (unchanged). Then, if `meter.reads_slots`: `found = meter.readings_with_sources()` (guarded; catch `RecordingWouldStop` exactly as today), emit `reading_info({n: (r.source, r.unit)})` and `readings({n: r.value})`; else today's `meter.readings()`.
  - Panel: `_on_reading_info` stores `self._reading_info`; slot rows show `f"{slot} · {source}"` in column 0 and `reading_text(value, unit)`; 123 rows keep the inputs×statistics table, values via `reading_text(value, None)` and the `(at … s)` suffix as today. Connect only `if hasattr(worker, "reading_info")`.
  - Log tab: header = `MODELS[model].display_name`, plus ` ({ident})` only when two offered instruments share a display name; checkbox text `reading_label(reading)`; keys unchanged (presets and CSV columns must not change).
- [ ] **Step 4: Run listed files + `tests/desk/test_log_worker.py`; expect PASS.**
- [ ] **Step 5: Commit** "Readings: source and unit for slot meters, one label helper, plain names in the Log tab".

---

### Task 8: Analyse keeps the record the person picked (D1)

**Files:**
- Modify: `src/freescope/desk/analyse_tab.py` (`_rebuild` ~358, `on_capture_saved` ~382, `_on_pick`), `src/freescope/desk/window.py` (`_on_open_external` ~690)
- Test: `tests/desk/test_analyse_tab.py`, `tests/desk/test_window.py`

**Interfaces:**
- Produces: `AnalyseTab.show_latest(record) -> None` (select the first entry and stop following a pick: what Open does); `AnalyseTab.on_capture_saved(rec)` switches to the first entry only when the person has not picked a Library record. First entry label: `f"Latest saved capture – {rec.name} ({rec.client}, {HH:MM:SS})"` (client omitted when empty), `"Latest saved capture"` when none.

- [ ] **Step 1: Failing tests**

```python
def test_saved_capture_does_not_steal_a_pick(analyse_tab, two_records):
    analyse_tab.capture_combo.setCurrentIndex(2); analyse_tab.capture_combo.activated.emit(2)
    analyse_tab.on_capture_saved(newer)
    assert analyse_tab.capture_combo.currentData().npz == picked.npz

def test_saved_capture_followed_when_on_latest(analyse_tab):
    # index 0 selected → a new save shows the new capture

def test_open_shows_latest_and_resumes_following(window):
    # window._on_open_external(record) → Analyse shows it at index 0; a later save follows again

def test_latest_label_names_instrument(analyse_tab, record_from_fluke):
    assert analyse_tab.capture_combo.itemText(0).startswith("Latest saved capture – Fluke 123 1 (Fluke 123, ")
```

- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement** — `self._pinned = False`; connect `capture_combo.activated` (user action only) → `_pinned = index > 0`; `on_capture_saved` refreshes and selects index 0 only when not pinned; `show_latest` sets `_pinned = False` then behaves like today's `on_capture_saved`. Window `_on_open_external` calls `analyse_tab.show_latest(record)`. Rename "Current capture" text everywhere it is shown (help.html too).
- [ ] **Step 4: Run; expect PASS.**
- [ ] **Step 5: Commit** "Analyse: a picked record stays picked; first entry is the latest saved capture".

---

### Task 9: Docs and screenshots

**Files:**
- Modify: `src/freescope/desk/help.html` (any text that changed: Sync clock, shortcuts, capture bar on meter pages, Latest saved capture, Free), `README.md` meter-panel description if it names old controls, `docs/images/*` via `tools/desk_screenshots.py`
- Test: `tests/desk/test_help_text.py`

- [ ] **Step 1:** grep help.html/README for "Sync meter clock", "Current capture", "Scope free", "Hantek page only", "Panel timebase", "Both channels"; update wording; run `tests/desk/test_help_text.py`.
- [ ] **Step 2:** `QT_QPA_PLATFORM=offscreen python tools/desk_screenshots.py` (offscreen, demo mode, temp folders — the script's own safety); the panel helper `_panel_answered` may need `clock_button` only. Look at the three PNGs.
- [ ] **Step 3: Full suite in two halves** — `python -m pytest --ignore=tests/desk -q` then `python -m pytest tests/desk -q`. Expected: all pass (the known load-sensitive `test_cancel_while_waiting_for_trigger` may fail under load; rerun that file alone).
- [ ] **Step 4: Commit** docs + images: "Docs: help and README follow the consistent meter pages; screenshots re-shot".

After Task 9 the controller re-runs the council (Opus, Neon, Sol) on fresh screenshots.
