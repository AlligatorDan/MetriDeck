# MetriDeck Desk Design System

> **Purpose:** Authoritative visual language, layout grammar, color tokens, and widget invariants for MetriDeck's PySide6 desktop app (`metrideck.desk`). Contributors and AI agents building new instrument panels (Phase 3A+), auxiliary I/O views (Phase 3B), or the Run Monitor (Phase 4) must follow this guide so every instrument feels like one cohesive bench suite.

---

## 1. Core Principles

1. **Scope-First Canvas:** The active measurement surface (oscilloscope plot, live digital readout, or bench overview) owns the full left-hand workspace (`stretch = 1`). Configuration controls live in a collapsible right-hand inspector (`360 px` max starting width) that can be hidden with one click (`Hide controls` / `Show controls`) for edge-to-edge viewing.
2. **Data-Model Split ([ADR 001](adr/001-meter-workspace.md)):**
   - **Waveforms** owns bench oscilloscopes and the **All instruments** (`BenchView`) overview. Selecting a ScopeMeter in Waveforms borrows its single live panel from Meters rather than duplicating controls or workers.
   - **Meters** owns the live watch deck (`MeterWatchDeck`), ScopeMeter digital/DMM views, SCPI bench DMMs, the multimeter of a handheld scope (whose oscilloscope is in Waveforms), and OpenLCR sweep/batch workflows.
   - **Supplies & Loads** owns every panel of a power supply or electronic load, and **I/O** owns the I/O boards with their terminal (see 4.7).
   - **Log**, **Analyse**, **Report**, and **Library** consume shared readings, captures, logs, sweeps, and batches from all of them.
3. **Cross-Scope Uniformity:** Switching between a Hantek DSO2D15, a Fluke 190-202, a Siglent HD, a Rigol DHO or a Hantek 2C/2D handheld keeps the exact same spatial muscle memory: top instrument pill strip → acquisition action bar (`Capture` / `Live` / `Depth` / `Hide controls`) → wide waveform canvas + quick-stats footer → right-hand channel/trigger inspector cards.
4. **Zero Spreadsheet Chrome for Instrument Readouts:** Key-value instrument readouts and secondary settings must match the visual style of option selections (muted form labels on the left, rounded recessed value pills on the right inside elevated cards)—never raw Excel-like gridlines or harsh spreadsheet headers.
5. **1280×800 Baseline Fit Budget:** Every primary view (Waveforms, Meters with deck collapsed, BenchView with two populated lanes, Analyse, Library, Log, Report) must fit a `1280×800` window cleanly with zero horizontal scrollbars in control columns and zero clipped footer labels.
6. **Headless-First Separation:** Visual tokens live in `src/metrideck/service/theme.py` (`desk_stylesheet(dark)`) and `src/metrideck/colours.py`. Applying `desk_stylesheet(dark)` happens on `MainWindow._apply_theme()` (never globally on `QApplication` in `apply_dark`/`apply_light`), keeping `ServiceTray`'s Fusion `QStyle` identity untouched.

---

## 2. Color Tokens (Dark & Light)

Defined in [`src/metrideck/service/theme.py`](../src/metrideck/service/theme.py) (`desk_stylesheet`) and [`src/metrideck/colours.py`](../src/metrideck/colours.py).

### Surfaces, Borders & Typography

| Token | Dark | Light | Usage |
| --- | --- | --- | --- |
| `bg` (Window canvas) | `#1b1d22` | `#efefef` | Main tab canvas, recessed areas behind cards |
| `surface` (Elevated card) | `#232730` | `#ffffff` | `QGroupBox` cards, `#benchLaneCard`, table headers |
| `footer_surface` (in `plot.py`) | `#20232b` | `#ffffff` | `#waveformFooter` elevated plot footer |
| `recessed` (Input / pill fill) | `#15171c` | `#f8f9fb` | `QLineEdit`, `QComboBox`, `QSpinBox`, `#flukeKVTable` value pills, lists & tables |
| `border` | `#323744` | `#cfd5df` | Card outlines, input borders, option pill outlines |
| `border_subtle` | `#282c36` | `#dce1e8` | Row hairlines, splitter handles, tab bar bottom hairline |
| `fg` (Primary text) | `#e6e9ef` | `#181c24` | Primary labels, active values, headings |
| `muted` (Secondary text) | `#949cab` | `#5c6474` | Form row labels, inactive tab labels, table headers, folder paths |
| `accent` (Interactive focus / active) | `#3b82f6` | `#1f6fbf` | Active tab underline, focused input border, active instrument pill border |
| `btn_bg` / `btn_hover` / `btn_pressed` | `#272b35` / `#313643` / `#1f232c` | `#ffffff` / `#f0f3f7` / `#e3e8ef` | Standard secondary buttons |

### Semantic Actions & Channel Identity

The channels have two colours in the light theme: one for lines, bars and swatches (`colours.trace`) and a darker one for text (`colours.text`).

| Role | Dark | Light | Where Used |
| --- | --- | --- | --- |
| **Primary CTA** (`capture_style`) | `#1f6fbf` (blue fill, white text) | `#1f6fbf` | `Capture`, `Capture all`, `Run`, `Start`, `Export`, `Run Sweep` |
| **Active Live / Streaming** (`live_style`) | Green fill while frames stream | Green fill | `Live` toggle button (only green while actively streaming), `Live · Pause` in watch deck |
| **Channel 1 / A** (`ch1`) | `#f2c744` | line `#b8860b`, text `#8a6500` | Trace, axis, swatch, channel button, `QGroupBox[accent="ch1"]` 3 px left bar |
| **Channel 2 / B** (`ch2`) | `#3fc1f5` | line `#0077aa`, text `#00628c` | Trace, axis, swatch, channel button, `QGroupBox[accent="ch2"]` 3 px left bar |
| **Channel 3 / C** (`ch3`) | `#5fd38d` | line `#1d8a4c`, text `#17703d` | 4-channel scopes (`QGroupBox[accent="ch3"]`) |
| **Channel 4 / D** (`ch4`) | `#ff8c69` | line `#c2502b`, text `#a3411f` | 4-channel scopes (`QGroupBox[accent="ch4"]`) |
| **Generator** (`gen`) | `#e070d8` | line `#a0309a`, text `#8a2585` | DDS / AWG card (`QGroupBox[accent="gen"]`) and status indicator |
| **Status Dots** (`green` / `amber` / `red`) | `colours.trace(...)` | `colours.trace(...)` | Top instrument strip pills, status bar, BenchView lane headers, watch deck tiles |

---

## 3. Spatial Layout Grammar

### Top-Level Window (`MainWindow`)
```
┌─────────────────────────────────────────────────────────────────────────┐
│ Menu bar (File · Capture · Analyse · View · Help)                       │
├─────────────────────────────────────────────────────────────────────────┤
│ Waveforms|Meters|Supplies & Loads|I/O|Log|Analyse|Report|Library [Safe] │
│ ^^^^^^^^^ (2 px accent underline on the active tab)     Safe State ┘     │
├─────────────────────────────────────────────────────────────────────────┤
│ Active Tab Workspace                                                    │
├─────────────────────────────────────────────────────────────────────────┤
│ Status Bar (transient messages left · live connection badge right)      │
└─────────────────────────────────────────────────────────────────────────┘
```

### Waveforms Tab (Option B: Scope-First Canvas)
```
┌─────────────────────────────────────────────────────────────────────────┐
│ Instrument Strip: [All instruments] | [● Hantek] [● Fluke 190] [● LCR↗] [+ Add…] │
├───────────────────────────────────────────────────┬─────────────────────┤
│ [Capture] [Live] [Save frame] Depth [4 k] [Hide]  │ Read at HH:MM  [R]  │
│ Name [Capture 1]  [notes (optional)]              │ ┌─ CH1 / A ───────┐ │
│ ┌───────────────────────────────────────────────┐ │ │ ☑ On            │ │
│ │                                               │ │ │ V/div   [1 V  ] │ │
│ │               WaveformView Plot               │ │ │ Offset  [0 V  ] │ │
│ │          (1 px rounded canvas border)         │ │ │ Coupling[DC   ] │ │
│ │                                               │ │ │ Probe   [1    ] │ │
│ └───────────────────────────────────────────────┘ │ └─────────────────┘ │
│ ┌───────────────────────────────────────────────┐ │ ┌─ CH2 / B ───────┐ │
│ │ CH1 3.46 Vpp · 1.17 V rms · 1.000 kHz | CH2 … │ │ │ ...             │ │
│ │ Cursor A / B / Δ / 1/Δt tabular readout       │ │ └─────────────────┘ │
│ │ Show: [CH1][CH2] | Math: [+ Math] [Scope|Fit] │ │ ┌─ Timebase & trg ┐ │
│ └───────────────────────────────────────────────┘ │ │ ...             │ │
└───────────────────────────────────────────────────┴─────────────────────┘
  Left: Canvas (stretch = 1)                          Right: Inspector (≤ 360 px)
```

---

## 4. Component Patterns & Implementation Contracts

### 4.1 Elevated Cards & Channel-Accent Bars
- Use `QGroupBox` for inspector sections (`CH1`, `CH2`, `Timebase and trigger`, `Generator`, `Readings`, `Other settings`, `Meter controls`, `Saved memory`, `Include`).
- Always color channel/generator card titles via `setup_form.titled(box, title, key, dark)`:
  - Sets dynamic property `box.setProperty("accent", key)` and re-polishes so `desk_stylesheet` applies the `3 px` left accent border.
  - Keeps `box.setStyleSheet(f"QGroupBox::title {{ color: {hex}; }}")` exact (guarded by unit tests).
- Inside cards in a `360 px` inspector, use tight layout margins (`0, 2, 0, 2`) because `QGroupBox` already provides `4 px` horizontal QSS padding.

### 4.2 Collapsible Right Inspector (`setup_form`)
- Always construct scope panels with `setup_form.split(controls_scroll, canvas)` (defaults to `controls_on_right=True`, `SETUP_COLUMN_W = 360`).
- Attach `setup_form.make_controls_toggle(controls_scroll, split)` on the acquisition bar so every scope panel offers identical `Hide controls` / `Show controls` behavior.
- Pre-build channel and trigger cards immediately for any scope model with a known writable setup map (e.g., Hantek `CaptureTab`, Fluke `190-2ch`), keeping controls disabled until the first settings read completes.

### 4.3 Option-Pill Key-Value Tables (`#flukeKVTable` + `_OptionPillDelegate`)
- For read-only instrument values (`Readings`, `Other settings`), keep `QTableWidget` underneath (preserving accessibility, row sizing, and test contracts) while rendering in the exact visual language of option controls:
  - `setObjectName("flukeKVTable")`, `setShowGrid(False)`, `setFrameShape(QFrame.NoFrame)`, `setSelectionMode(QTableWidget.NoSelection)`, `setFocusPolicy(Qt.NoFocus)`.
  - `_OptionPillDelegate` paints column 0 as muted form labels and columns 1+ as rounded recessed option pills (`4 px` radius, matching `QLineEdit` / `QComboBox`), honoring `Qt.ForegroundRole` for stale-reading dimming.
  - Hide the horizontal header on 2-column key-value tables inside a titled `QGroupBox`; keep a clean borderless header on multi-channel tables (`Reading | A | B`) where column letters distinguish channels.
  - Dynamically fit table height to rows (`_fit_readings_height`, `_fit_settings_height`) and hide `Other settings` when it has zero rows under a settings form.

### 4.4 Primary vs. Secondary Actions
- Reserve `capture_style(dark)` (solid `#1f6fbf` blue fill) for the **one primary action per view**:
  - Waveforms: `Capture` / `Capture A+B` / `Capture all`
  - Meters (OpenLCR): `Run Sweep`
  - Log: `Start`
  - Analyse: `Run`
  - Report: `Export`
- Secondary actions (`Live`, `Save current frame`, `Refresh`, `Raw setup…`, `Hide controls`, `Open in Excel`, `Delete`) stay neutral (`btn_bg`) so the primary trigger stands out immediately.

### 4.5 `WaveformView` Quick Stats & Footer
- Non-compact `WaveformView` wraps its footer in `#waveformFooter` (`QFrame`, `6 px` rounded card) containing:
  1. Colored per-channel quick-measurement strip (`Vpp · V rms · Freq`, hidden when no capture is loaded).
  2. Tabular-figure cursor table (`Cursor A`, `Cursor B`, `Δ (B − A)`, `1/Δt`), with `_sync_readout_height()` ensuring polish + layout activation + `4 px` breathing room so `1/Δt` never clips.
  3. Channel visibility pills (`Show:`), math bar (`Math:`), and `Scope view` / `Fit signals` segmented toggle.

### 4.6 Multi-Row Data Tables & Lists (`Library`, `Log`, `Analyse`, `Report`, `OpenLCR`)
- Globally styled via `desk_stylesheet(dark)`: `6 px` rounded `recessed` container, `1 px` border, subtle bottom row dividers (`border_subtle`), muted `surface` headers (`8.5 pt` semibold), and `setShowGrid(False)` to eliminate harsh vertical gridlines.
- Always stretch the last column (`horizontalHeader().setStretchLastSection(True)`) so tables never leave awkward empty right-hand voids.

### 4.7 Tabs for What Is Switched (`Supplies & Loads`, `I/O`)
- **Strip:** `desk/strip.py` is the one strip of instruments. `Strip` has a chip for each instrument (`name · address`), a dot with its state, and a dashed chip that adds another. **Waveforms** draws its own chips with the same functions (`chip_style`, `dot`), so all tabs look alike. It stands directly under the tab bar, without a margin.
- **Page:** below the strip, margins of `10 px`, on the same background as the other tabs (`setAutoFillBackground(True)`), not on that of the bars.
- **Cards:** a `QGroupBox` with the instrument (or `Outputs`, `Inputs`, `Commands`, `Terminal`) as its title. Its first line has the name and address in `muted`, badges, the state in words, then the buttons.
- **Rows:** one for each output: name, state in words, one button for each value (what is true is marked, not what was clicked), readouts in bold monospace, then the fields with **Set** or **Apply** at the right edge. A `3 px` bar at the left has the channel colour (`CH1` to `CH3` as on a scope), and so has the channel's name. What is no channel has a neutral bar.
- **Colours:** green is only what is on, red only what switches off or has failed. **Apply**, **Set** and **Read** are ordinary buttons; there is no blue primary button on these tabs.

---

## 5. Extending the UI in Phase 3A–4

When implementing upcoming roadmap phases, preserve these patterns:

- **Phase 3A (Siglent HD / Rigol DHO Scopes & YAML SCPI Profiles):**
  - Register new scope panels into `InstrumentsPage` so they appear automatically as pills in the top horizontal `InstrumentList` strip and lanes in `BenchView`.
  - Reuse `setup_form.split()`, `setup_form.make_controls_toggle()`, `setup_form.titled(..., accent="ch1".."ch4")`, `WaveformView`, and `CaptureMeta` so a 4-channel Siglent/Rigol scope shares the exact same chrome as Hantek and Fluke.
  - YAML SCPI DMMs belong in **Meters** (with watch-deck tiles + elevated control cards using the same option-pill grammar), supplies and loads in **Supplies & Loads**.
- **Phase 3B (Auxiliary Bench I/O):**
  - Done with 4.7. A new kind of channel gets a row like the others, never a widget of another look. A value and a fault are never shown together, and what nobody knows is `UNKNOWN`, not the last value.
- **Phase 4 (Run Tab — Test Workflows & Live Monitor):**
  - Follow the same asymmetric split: live step list + active trace/sweep preview + Aux I/O guard strip on the left (`stretch = 1`), UUT metadata / limits / emergency **Safe-Stop** controls on the right, and a primary blue **Run Plan** CTA.

---

## 6. Verification Checklist for UI Changes

1. Run the full offline suite: `$env:QT_QPA_PLATFORM='offscreen'; python -m pytest -n auto -q`.
2. Verify `1280×800` fit invariants (zero horizontal scrollbar in inspector columns, zero clipped footer rows, two BenchView lanes fit without vertical scrolling).
3. Render and visually inspect both **Dark** and **Light** screenshots at `1280×800` with real system fonts (`Segoe UI`) before committing.
