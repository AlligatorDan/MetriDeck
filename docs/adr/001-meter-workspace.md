# ADR-001: Meter Workspace UI Boundary (`Waveforms` vs. `Meters`)

* **Status:** Accepted
* **Date:** 2026-12-13
* **Amended:** 2026-12-26 ([Section 7](#7-amendment-two-more-tabs-2026-12-26)): tabs of their own for supplies and loads, and for I/O boards.
* **Phase Gate:** Phase 1 deliverable **P1.4** — mandatory prerequisite before any Phase 2 UI implementation.
* **Roadmap Reference:** [MetriDeck Strategic Roadmap](../metrideck-strategic-roadmap.md) (Section 2 Invariant #2, and Phases 1 and 2 under Released Phases).

---

## 1. Context

MetriDeck currently defines five top-level tabs in `MainWindow` ([`src/metrideck/desk/window.py`](../../src/metrideck/desk/window.py)):

```
Capture | Log | Analyse | Report | Library
```

Today, tab 0 (**Capture**) renders `InstrumentsPage` ([`src/metrideck/desk/instruments_page.py`](../../src/metrideck/desk/instruments_page.py)), which holds a left-hand `InstrumentList` and a `QStackedWidget` containing:

1. `CaptureTab` ([`src/metrideck/desk/capture_tab.py`](../../src/metrideck/desk/capture_tab.py)) — the bench oscilloscope workspace for the Hantek DSO2D15 (`CH1`/`CH2` timebase, trigger, acquisition, waveform generator).
2. One `FlukePanel` ([`src/metrideck/desk/fluke_panel.py`](../../src/metrideck/desk/fluke_panel.py)) per configured Fluke ScopeMeter (`fluke123`, `fluke199c`, `fluke190`, `fluke190-2ch`) — live readings, setup editor, and waveform/TrendPlot/MinMax download.
3. `BenchView` ([`src/metrideck/desk/bench_view.py`](../../src/metrideck/desk/bench_view.py)) — the `"All instruments"` compact multi-lane overview and bench-wide **Capture all** action saving coordinated captures into Library Groups (`groups/`).

Phase 2 expands MetriDeck well beyond single-shot oscilloscope captures into dedicated meter and component-characterization workflows:

* **P2.1:** High-visibility live digital readouts with native units, range/mode indicators, live min/max/avg trend strips, and synchronized multi-instrument logging.
* **P2.2:** Generalized Fluke 120 & 190C family support (saved device memory recall, screen dumps, min/max envelope capture, simulated Fluke 199C alongside Fluke 123 in `--demo`).
* **P2.3:** OpenLCR (`FNIRSI LC1020E`) automated frequency sweeps (100 Hz – 100 kHz plotting `C`/`L`/`R`/`Z` + `ESR`/`D`/`Q` vs. frequency) and component batch logging (`Part #1`, `Part #2`, ... with nominal/tolerance pass-fail verdicts).
* **P2.4:** Cross-instrument correlation (e.g., a meter threshold or out-of-spec ESR bookmarking a log row and/or triggering a synchronized oscilloscope capture).

Before writing Phase 2 UI code, **Architectural Invariant #2** requires locking the UI boundary between two competing options:

* **Option A (Device-Adaptive Capture):** Keep a single **Capture** tab whose UI swaps dynamically based on the selected instrument (Scope view vs. Meter/LCR sweep view).
* **Option B (Data-Model Split):** Split top-level acquisition into **Waveforms** (oscilloscopes) and **Meters** (ScopeMeters, LCR sweeps, SCPI bench DMMs), both feeding one shared **Log**, **Analyse**, **Library**, and **Report** pipeline.

---

## 2. Decision

**Accept Option B (Data-Model Split)** and lock it as the UI architecture for Phase 2 onward.

Top-level acquisition in `MainWindow` splits cleanly by data model into two dedicated workspaces:

1. **Waveforms** — trigger-aligned time-domain oscilloscopes (Hantek DSO2D15 today; Siglent HD and Rigol DHO families in Phase 3A).
2. **Meters** — scalar, envelope, TrendPlot, frequency-sweep, and component-batch instruments (Fluke 120 / 190C ScopeMeters, OpenLCR `FNIRSI LC1020E` in Phase 2; OWON XDM1041 and Siglent SDM3045X SCPI bench DMMs in Phase 3A).

Both acquisition workspaces feed **one shared downstream pipeline**: **Log**, **Analyse**, **Report**, and **Library** (along with bench-wide synchronized **Capture all** and Phase 2 cross-instrument trigger correlation saving correlated artifacts under shared Library **Groups**).

### Why Option A (Device-Adaptive Capture) Was Rejected

1. **Incompatible Acquisition Models:** Bench oscilloscopes revolve around trigger conditions, timebases (`s/div`), sample depth, and channel vertical scaling. Meters and LCR bridges revolve around continuous digital readouts (`R1`–`R4`), measurement function/range, frequency-sweep grids (`100 Hz`–`100 kHz`), stabilization-triggered component batching, and nominal/tolerance pass-fail limits. Forcing both models behind one tab label blurs mental models and leads to awkward mode-switching chrome.
2. **Control & Shortcut Overload:** Cramming scope timebase/trigger bars, live large-digit DMM readouts, LCR sweep tables/Bode plots, and component batching buttons into one adaptive tab creates bloated layouts and conflicting keyboard/action semantics (e.g., single waveform capture vs. sweep start vs. batch part accept).
3. **Side-by-Side Bench Workflows:** Engineers routinely monitor a power rail or ESR sweep on a meter while inspecting ripple on a scope. Separating **Waveforms** and **Meters** keeps each workspace focused and sets up clean multi-instrument correlation in P2.4 without hiding one instrument family inside another's tab.

### Strict Enforcement of Architectural Invariant #2 (Zero Duplication)

> **Forbidden:** Duplicating Fluke controls across both a **Waveforms**/**Capture** tab and a **Meters** tab.

Fluke 123 / 199C / 190 Series II ScopeMeters are handheld instruments that bridge both scalar readings and waveform/TrendPlot/MinMax records. Under Option B:

* **Single Home:** When Phase 2 introduces **Meters**, every `FlukePanel` migrates completely out of **Capture** (renamed/narrowed to **Waveforms**) into **Meters**.
* **No Feature Loss:** Inside **Meters**, `FlukePanel` retains all existing ScopeMeter capabilities—live readings, setup editor, device memory recall, screen dumps, waveform capture, min/max envelope capture, and TrendPlot download—emitting the exact same `CaptureRecord` (`.npz` + `.json` sidecar) and log files into **Log**, **Analyse**, **Library**, and **Report**.
* **Zero Overlap:** **Waveforms** contains zero Fluke panels or meter controls; **Meters** contains zero bench oscilloscope (`CaptureTab`) controls.
* **Read-only Hantek monitor (2026-12-13):** when Hantek measurement tiles are on the watch deck, selecting one shows `HantekMeterPanel` in the **Meters** workbench: a Meter view of every scalar measurement per channel and a Waveform view of the same live frame. It owns no worker and sends the scope nothing (it shows the frames **Live All** already streams for those tiles); capture, save, Live and settings stay on the Hantek's page in **Waveforms**, which its **Open in Waveforms** button opens. The invariant above therefore still holds: no `CaptureTab` control exists in **Meters**.
* **ScopeMeters open in Waveforms (2026-12-14, the owner's request):** picking a Fluke 123 or 199C (any ScopeMeter) in the **Waveforms** list, or its lane in **All instruments**, opens that meter there in its Waveform view instead of jumping to **Meters**. It is not a second panel: `InstrumentsPage` borrows the one `FlukePanel` that `MetersPage` owns (`MetersPage.lend_panel`) and gives it back (`reclaim_panel`, in the view it had in **Meters**) whenever **Waveforms** stops showing, so each meter still has one panel and one worker, and no control exists twice. An OpenLCR has no waveform: its row still jumps to **Meters**.

---

## 3. Tab & Data-Model Architecture

### Top-Level Workspace Split & Shared Pipeline

```
+-----------------------------------------------------------------------------+
|                                  MainWindow                                 |
+---------------------------+---------------------------+---------------------+
|  Waveforms                |  Meters                   |  Bench Coordination |
|  (Time-Domain Scopes)     |  (Meters, LCR, ScopeMeter)|  (Capture all /     |
|  - Hantek DSO2D15         |  - Fluke 120 / 190C       |   P2.4 Cross-Trig)  |
|  - Future: Siglent HD,    |  - OpenLCR (FNIRSI LC1020)|                     |
|    Rigol DHO              |  - Future: SCPI DMMs      |                     |
+-------------+-------------+-------------+-------------+----------+----------+
              |                           |                        |
              |  CaptureRecord (.npz/.json), Log rows,             |
              |  Sweep tables, Batch pass/fail, Group manifests    |
              v                           v                        v
+-----------------------------------------------------------------------------+
|                         Shared Downstream Pipeline                          |
|                                                                             |
|   [ Log ]  ----->  [ Analyse ]  ----->  [ Library ]  ----->  [ Report ]     |
|   Unified          Offline DSP,         Single records &     Excel (.xlsx), |
|   multi-meter      pulses/FFT/math,     Library Groups       CSV/Parquet,   |
|   rows             sweep & envelope     (`groups/`)            HTML/PDF       |
+-----------------------------------------------------------------------------+
```

### Tab Responsibilities & Produced Artifacts

| Top-Level Tab | Instrument / Domain Scope | Primary UI Surface | Core Data Artifacts Emitted |
|---|---|---|---|
| **Waveforms** | Bench oscilloscopes (`dso2d15`, future LAN SCPI scopes) | Channel/timebase/trigger controls, waveform plot, math channels, AWG panel | `CaptureRecord` (`.npz` + `.json` sidecar) |
| **Meters** | Fluke ScopeMeters (`fluke123`, `fluke199c`, `fluke190`), OpenLCR, future SCPI DMMs | High-visibility readout panel, min/max/avg trend strips, Fluke waveform/TrendPlot/setup panel, LCR frequency-sweep plot & batch table | Scalar reading streams, `CaptureRecord` (Fluke scope/TrendPlot/MinMax), LCR sweep tables & batch pass/fail records |
| **Log** | All scalar & multi-instrument logging sources | Interval/stop rules, channel selection, live log status | Synchronized multi-instrument CSV/Parquet logs & triggered waveforms |
| **Analyse** | Any saved waveform, TrendPlot, or sweep record | Measurements, event finder, period stats, FFT spectrum, math | Updated `.json` sidecar analyses (`CaptureRecord`) |
| **Library** | All captures, logs, sweeps, and correlated bench runs | Record browser, rename/notes, folder/group filter, **Groups** (`groups/`) | Organized `CaptureRecord` entries and multi-instrument Group manifests |
| **Report** | Selected records, logs, sweeps, and Library Groups | Selection checklist, metadata/notes, export controls | `.xlsx` workbooks, CSV/raw archives (and Phase 4 HTML/PDF/JSON) |

*(Note: Bench-wide **Capture all** and Phase 2 P2.4 cross-instrument trigger rules operate across **Waveforms** and **Meters** via the background service/coordinator and write correlated captures into a shared Library Group under `groups/` so **Analyse** and **Report** inspect them together.)*

---

## 4. Headless-First Parity (Invariant #1)

Per Architectural Invariant #1, **Waveforms** and **Meters** are strictly presentation layers over headless core modules that carry **zero `PySide6` imports**:

* **Core Packages:** `metrideck.instruments`, `metrideck.service`, `metrideck.datalog`, `metrideck.waveform`, `metrideck.pytest_plugin`, and `metrideck.desk.library` / `metrideck.desk.report` headless paths remain free of `PySide6`.
* **Four Equal Entry Points:** Every capability exposed in **Waveforms** or **Meters** (scope capture, meter readout, TrendPlot/MinMax download, LCR frequency sweep, component batch check, cross-instrument trigger capture) must first exist in the core service/API layer and work identically across:
  1. CLI (`metrideck` — e.g., `capture`, `measure`, `watch`, `fluke`, `log`, and Phase 2 LCR/sweep subcommands)
  2. Python API (`Scope` / `Instrument` / headless runners)
  3. `pytest` plugin (`pytest11` entry point)
  4. Deterministic `--fake` / `--demo` simulator
* **Packaging Guardrail:** Base `pip install metrideck` (without `[gui]`) must continue to import and execute all headless waveform, meter, LCR, logging, and reporting workflows cleanly (verified in CI by `tools/verify_release_artifacts.py`).

---

## 5. Phase 2 Migration Plan

1. **P1.4 (This ADR — Gate):** Merge `docs/adr/001-meter-workspace.md` before writing any Phase 2 GUI code.
2. **P2.1 (Meters Tab & Unified Readout/Logging):**
   * Rename/narrow `MainWindow` tab 0 from **Capture** to **Waveforms** and introduce **Meters** as tab 1 (`TABS = ("Waveforms", "Meters", "Log", "Analyse", "Report", "Library")`).
   * Build the live high-visibility digital readout panel (native units, range/mode indicators, live min/max/avg trend strips) wired to the unified logging engine and Library.
3. **P2.2 (Atomic Fluke Migration & 120/190C Expansion):**
   * Move `FlukePanel` instantiation (`fluke123`, `fluke199c`, `fluke190`, `fluke190-2ch`) out of `InstrumentsPage` (**Waveforms**) into **Meters** in one atomic change so Fluke controls never exist in both tabs simultaneously.
   * Generalize optical-serial handling for Fluke `123/124/125` and `192C/196C/199C/215C/225C`, add device memory recall, screen dumps, min/max envelope capture, and add simulated Fluke 199C alongside Fluke 123 in `--demo`.
   * Preserve bench-wide **Capture all** across both **Waveforms** and **Meters**, saving coordinated captures into shared Library **Groups** (`groups/`).
4. **P2.3 (OpenLCR Workspace inside Meters):**
   * Add OpenLCR (`FNIRSI LC1020E`) defensive USB-CDC driver + `FakeLCR` in core, then expose automated frequency sweeps (`100 Hz` – `100 kHz`) and component batch logging (`Part #1`, `Part #2`, ... with nominal/tolerance limits) inside **Meters**, feeding **Library** and **Report**.
5. **P2.4 (Cross-Instrument Correlation):**
   * Connect **Meters** threshold/anomaly rules (voltage sag, current spike, out-of-spec ESR) to bookmark **Log** rows and trigger synchronized **Waveforms** captures saved under the same Library **Group** and exported together in **Report**.
6. **Phase 3A / Phase 4 Alignment:**
   * Future LAN/SCPI bench oscilloscopes (Siglent HD, Rigol DHO) plug into **Waveforms**; future SCPI bench DMMs (OWON XDM1041, Siglent SDM3045X) plug into **Meters**; Phase 4's automated test sequencer (`Run` tab) orchestrates both through the headless workflow engine.

---

## 6. Consequences & Guardrails

* **Positive:**
  * Clear mental model for users: time-domain scopes live in **Waveforms**; DMMs, ScopeMeters, and LCR meters live in **Meters**; downstream analysis, browsing, and reporting stay unified.
  * Prevents `InstrumentsPage` and `CaptureTab` from accumulating unrelated meter/LCR/DMM UI complexity.
  * Clean incremental path for Phase 2 (OpenLCR), Phase 3A (multi-vendor SCPI scopes & DMMs), and Phase 4 (`Run` sequencer).
* **Trade-offs & Mitigations:**
  * *Six top-level tabs (`Waveforms`, `Meters`, `Log`, `Analyse`, `Report`, `Library`):* Keep tab labels concise and ensure **Capture all** / bench status remains accessible without hunting across tabs.
  * *Fluke dual-role instruments:* Users opening MetriDeck for a Fluke ScopeMeter must look in **Meters** rather than **Waveforms** for both scalar readouts and Fluke waveform/TrendPlot downloads; document this clearly in the offline User Guide (`help.html`) and README during P2.2.
* **Mandatory PR Review Checklists for Phase 2+:**
  * Reject any PR that leaves or re-introduces `FlukePanel` or meter/LCR widgets inside **Waveforms** (`CaptureTab`).
  * Reject any PR that duplicates **Log**, **Analyse**, **Library**, or **Report** logic inside **Meters** instead of emitting shared `CaptureRecord` / log / group artifacts.
  * Verify `python tools/verify_release_artifacts.py --dist dist` continues to pass its PySide6-free headless checks as new **Meters** core modules are added.

---

## 7. Amendment: Two More Tabs (2026-12-26)

The owner asked for a tab for power supplies and electronic loads, and one for I/O boards ([design](../superpowers/specs/2026-12-26-desktop-io-and-supplies-design.md)). There are eight top-level tabs now:

```
Waveforms | Meters | Supplies & Loads | I/O | Log | Analyse | Report | Library
```

* **What decides where an instrument belongs is still its data model, and now also whether it is switched.** Scopes and meters are looked at; supplies, loads and boards switch something, so what counts there is who is in control, what is on, and how it becomes safe.
* **Supplies & Loads** has every panel of a supply or load, all on one page. The panels moved there from **Meters** (Phase 3A had put them there). **Meters** keeps the scalar meters.
* **I/O** shows one board at a time, with its messages beside it.
* **Zero duplication (Invariant #2) holds for both:** each panel is in one tab only. The watch deck in **Meters** can still show readings of a supply or load as tiles, and the **Log** records them, as with every instrument.
* **Eight tabs instead of six** is the price. The labels are short, `Ctrl+1` to `Ctrl+8` go by the order of the tabs, and all eight fit into a window 1280 px wide beside the **Safe State** button, which is in the corner of the tab bar so that it is in sight on every tab.
* **Headless first (Invariant #1):** the rules are in `metrideck.outputs`, `metrideck.auxio` and `metrideck.service`, without `PySide6`. Only the desktop can stop a script, send a typed line or write a register by its number, because a person has to be there for that.
