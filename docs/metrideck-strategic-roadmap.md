# MetriDeck Strategic Roadmap & Agent Reference Plan

> **Purpose:** Authoritative product scope, architectural invariants, and phased roadmap for contributors and AI coding agents working on `AlligatorDan/MetriDeck`.
> **Current Baseline:** `v0.5.0` (MIT, Python 3.10+, optional PySide6 `[gui]`, `[plot]`, `[fluke]`, `[io]`, `[parquet]`, and `[hdf5]` extras, background service, unified `metrideck` CLI, Python API, `pytest` plugin, built-in trigger-aligned simulator `--demo` / `--fake`).
> **Currently Tested Hardware:** Hantek DSO2D15 (`fw 3.0.0(230831.00)`), Fluke 123 (`V02.04`), Fluke 199C (`V08.04`), Fluke 190-202 (`V11.46`), and FNIRSI LC1020E (`OpenLCR`) on Windows 11 (x64).

---

## 1. Strategic Positioning, Disambiguation & Non-Goals

### Core Identity (What MetriDeck Is)
An **MIT-licensed, Python-native multi-instrument bench automation, test-sequencing, logging, analysis, auxiliary I/O, and reporting suite** unifying oscilloscopes, handheld ScopeMeters, DMMs, LCR meters, programmable DC supplies/loads, and microcontroller/Pi fixture I/O under one headless-first architecture (`GUI` + `CLI` + `Python API` + `pytest` + `--fake` simulator).

### Brand Disambiguation Rule (Mandatory Metadata Hygiene)
An unrelated physical exhibit manufacturer launched a trade-show booth structure under the same spelling (*"Metrideck™ is Agam's new patent pending double-deck system"* — [Agam, Sept 2026](https://www.agam.com/introducing-metrideck-rethinking-whats-possible-with-double-deck-exhibits/)).
* **Rule:** Every public metadata string (GitHub description, PyPI summary, README H1/subtitle, docs headers) must explicitly anchor `MetriDeck` to **electronics test instrumentation** (e.g., *"Open-source Python bench suite for oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instrumentation, auxiliary fixture I/O, and automated hardware test workflows"*).

### Market Gaps MetriDeck Targets
1. **Budget-Scope Automation & Reporting:** Vendor utilities lack test sequencing and reporting (*"Rigol's UltraSigma sends SCPI commands from a panel, and DHO800 scopes have browser-based Web Control, but neither sequences a test or writes a report"* — [TestFlow](https://testflowinc.com/blog/automate-rigol-siglent-instruments-without-coding)).
2. **Open-Source Multi-Meter Bench Logging:** HKJ's `TestController` supports hundreds of devices, *"but it is not open source"* ([EEVblog](https://www.eevblog.com/forum/testgear/open-source-project-ee-test-equipment-control/)). `sigrok` is effectively stalled upstream.
3. **Orphaned Fluke ScopeMeter Support:** *"FlukeView Forms software is discontinued and only runs on Windows XP/7 maximum"* ([Industrial Monitor Direct](https://industrialmonitordirect.com/blogs/knowledgebase/battery-powered-field-oscilloscope-selection-guide-for-industrial-use)), while replacement FlukeView-2 software retails for ~$389–$459 ([Test Equipment Depot](https://www.testequipmentdepot.com/fluke-flukeview2scm-flukeview-2-pc-software-package.html)).
4. **Batteries-Included Open Test Sequencer:** OpenTAP and OpenHTF ship neither bench drivers nor formatted reports (*"neither framework ships drivers for your bench... Neither framework writes a formatted customer report by default"* — [TestFlow](https://testflowinc.com/blog/opentap-vs-openhtf)), while NI TestStand carries per-station deployment licensing.

### Hard Non-Goals (DO NOT Build These)
Agents must **reject or defer** proposals that pull MetriDeck into losing battles:
* **No GPU/C++ real-time DSP rewrite:** Do not chase live-throughput or filter-graph parity with `ngscopeclient` (C++/Vulkan, targeting high-speed Ethernet/PCIe).
* **No logic-analyzer replacement:** Do not rebuild `PulseView`. Export `.sr` / `.vcd` files to hand off complex multi-channel digital captures instead.
* **No Turing-complete YAML scripting or node-graph spaghetti:** Workflows are structured sequences + sweeps with declarative limits. Complex branching or math belongs in a `python_hook` step or `pytest`, never custom YAML control-flow syntax.
* **No unverified driver sprawl or bespoke USB gadget drivers:** Prove the driver contract on **5 distinct hardware archetypes** first (see Section 2). Do not write one-off core drivers for dozens of proprietary USB relay/thermocouple dongles.
* **No PC-based real-time PID control or legacy Pi GPIO dependencies:** Do not implement tight closed-loop PID controllers in Python, and do not depend on `RPi.GPIO` or `pigpio` (broken on Raspberry Pi 5). Do not use Firmata/Telemetrix as the core I/O contract (keep it strictly as an optional external plugin if ever added).

---

## 2. Architectural Invariants (Mandatory Agent Rules)

Every PR or feature implementation must enforce these nine rules:

1. **Headless-First Parity:** Every instrument, I/O, and workflow capability (capture, meter log, LCR sweep, stimulus step, aux I/O read/write, workflow run, mask check, report build) must live in the core service/API layer first with **zero `PySide6` imports**. It must work identically across:
   * CLI (`metrideck`)
   * Python API (`Scope` / `Instrument` / `WorkflowRunner`, with `preserved()` rollback for scopes; supplies and loads [deliberately have none](design/output-safety.md#deliberately-out-of-scope-preserved))
   * `pytest` plugin (`pytest11` entry point)
   * Deterministic `--fake` / `--demo` simulator
2. **No UI Tab Duplication (Locked by ADR 001):** Resolved in [`docs/adr/001-meter-workspace.md`](adr/001-meter-workspace.md) as **Option B (Data-Model Split)**:
   * **Waveforms** holds bench oscilloscopes (and borrows a ScopeMeter's single live panel on demand for waveform captures) using the Scope-First Canvas layout (top instrument pill strip, wide waveform canvas, collapsible right-hand inspector).
   * **Meters** holds the live watch deck, Fluke ScopeMeters (including dedicated 4 mm DMM mode on `190-2ch`), and OpenLCR sweeps/batches.
   * Both feed one shared **Log**, **Analyse**, **Library**, and **Report** pipeline.
   * *Forbidden:* Duplicating a meter's panel or worker across both tabs.
3. **5-Archetype Hardware Contract:** Validate the driver layer across five distinct hardware archetypes before accepting broad community profiles:
   1. USB / LAN Bench Oscilloscope (Hantek DSO2D15 -> Siglent HD / Rigol DHO LAN SCPI)
   2. Optical-Serial Handheld ScopeMeter (Fluke 120 / 190C series)
   3. Frequency-Sweep LCR Meter (OpenLCR on FNIRSI LC1020E)
   4. Standard SCPI Bench DMM / Stimulus (OWON XDM1041, Siglent SDM3045X, OWON SPE6103, Siglent SPD1305X/SPD3303X-E, Siglent SDL1020X-E via YAML profile)
   5. Auxiliary Bench I/O (any microcontroller or Raspberry Pi with the user's own firmware or program, and Modbus RTU/TCP modules, each through a description file)
4. **Hybrid Driver Layer with Quirk Hooks:**
   * **Python Plugin Drivers** (`pyproject.toml` `entry_points` under `metrideck.drivers`) for stateful, binary, or non-standard protocols: Hantek USB, Fluke optical serial, OpenLCR, and Rigol/Siglent waveform transfers.
   * **Declarative YAML/TOML Profiles** for simple SCPI or text-serial DMMs, programmable DC supplies/loads, and auxiliary I/O (text commands or Modbus RTU/TCP). Profiles **must** support real-world firmware quirk fields—specifically per-command settling/pacing delays (e.g., Siglent SPD series needing ~300 ms delays after SCPI output toggles) and field scale/transform hooks (e.g., OWON XDM1041 SCPI `FREQ` scaling bug).
5. **Defensive Isolation for Moving-Target Firmware (OpenLCR):**
   * OpenLCR v1.0.0 is *"tested on one LC1020E, so expect rough edges"* and *"With the source release, the USB serial port also gets OpenLCR's own USB ID in place of the generic one it uses now"* ([Merulab OpenLCR](https://merulab.com/projects/openlcr)).
   * **Rule:** Never bind device discovery solely to OpenLCR's current generic USB VID/PID. Always support explicit manual COM/serial port selection, probe/version handshake verification, and strict response parsing.
6. **Cross-Platform Hygiene:** Avoid Windows-only runtime assumptions (`%LOCALAPPDATA%`, Win32 Recycle Bin calls, `.pyw`-only launches). Use `platformdirs`, `send2trash`, and OS-neutral subprocess/service handling so Linux/macOS HIL `pytest` runners work cleanly.
7. **Guaranteed Asymmetric Safe-State & Watchdog Semantics (Workflows & Aux I/O):**
   * Every automated workflow must enforce `setup -> steps -> teardown` where `teardown` **always executes** (*"Cleanup that always runs. Outputs disabled, loads disconnected, even when a step throws"* — [TestFlow](https://testflowinc.com/blog/test-sequencer-comparison)) on normal exit, step failure, monitor trip, timeout, disconnect, or operator abort.
   * **Asymmetric Safe States:** Every controllable output must declare an explicit per-channel safe state (e.g., power relay `OPEN`, cooling fan `100%` on thermal fault—never assume `0` is safe).
   * **One Path to Supplies and Loads:** Every program, workflow, and GUI control switches supplies and loads through the output engine (`src/metrideck/outputs`) in the background service, never over a connection of its own. Its rules and fault model are in [`docs/design/output-safety.md`](design/output-safety.md). Auxiliary I/O gets a separate controller (Phase 3B).
   * **Hardware Watchdogs:** Where an I/O board or Modbus module goes safe by itself without contact (its description file has `keepalive`), the background service must keep sending that message so a frozen host PC or dropped USB cable triggers fail-safe states autonomously in hardware (*"Hardware can automatically reset itself or place the system in a fail-safe mode when a watchdog timeout occurs"* — [EWB Design](https://www.plantation-productions.com/Electronics/EWB/EWB.html)).
8. **Data-Driven Limits & Unified `RunRecord` Schema:**
   * Test limits must live in configuration data, not hardcoded Python (*"Limits as data, not code. Upper and lower bounds live in configuration so a test engineer can change them without a code review"* — [TestFlow](https://testflowinc.com/blog/test-sequencer-comparison)).
   * Every workflow execution must emit a structured `RunRecord` (UUT ID/serial, operator, station/instrument inventory with firmware versions, per-step measurements with units/limits/verdict, auxiliary I/O telemetry, linked waveform/log/sweep artifacts, and timestamps) consumable by both the GUI monitor and all report exporters.
9. **Typed Auxiliary I/O Channels, Hardware Hygiene & Bus Locking:**
   * Describe every channel in the board's file as an output (named values or a number, always with a safe value) or an input, with physical units (`degC`, `V`, `A`, `RPM`, `%`) and explicit sensor faults (`open`, `range`, `stale`), never a number in place of a fault. Advice for the user's firmware: read calibrated external I2C/SPI sensor ICs (ADS1115, MAX31855/31856, INA226) locally instead of streaming raw noisy internal MCU ADC counts (note: Raspberry Pi has no onboard ADC, and Espressif documents offset/nonlinearity errors on internal ESP32 ADCs — [Espressif](https://developer.espressif.com/blog/2025/08/adc-performance/)).
   * **Persistent Serial & AVR DTR Hygiene:** The background service must hold MCU serial ports persistently during a session with configurable `dtr: false` / `boot_delay_ms` to prevent AVR Arduino auto-reset relay chatter between commands.
   * **Galvanic Isolation Path:** Support the same description file over raw TCP (Wi-Fi/Ethernet) as well as USB-CDC Serial so isolated-supply ESP32/Pi fixture nodes avoid mains-earth USB ground loops with benchtop oscilloscopes.
   * **One Owner per Cable:** The background service alone opens a serial port. One RS-485 cable is one board to MetriDeck, however many Modbus modules are on it, so two programs never talk on it at once ([Industrial Monitor Direct](https://industrialmonitordirect.com/blogs/knowledgebase/modbus-rtu-master-with-python-minimalmodbus-implementation-guide)).

---

## 3. Precursor — Phase 0: Atomic Rename Plan (`FreeScope` -> `MetriDeck`) — ✅ Completed

**Status:** Complete on `main` (tagged `v0.2.0`). Retained below as a record of rename invariants (including never reusing the `FreeScope` repo name on GitHub and maintaining zero legacy compatibility shims).

### Hard Guardrails for Phase 0
* **PyPI Pre-Flight Check (Human/Maintainer):** Verify `https://pypi.org/simple/metrideck/` returns `404 Not Found` before starting.
* **No Empty PyPI Placeholders:** Do not upload a stub package to squat the name—PyPI policy explicitly invalidates *"name squatting (package has no functionality or is empty)"* ([PyPI Name Retention](https://docs.pypi.org/project-management/name-retention/)). Claim the slug by publishing a real, working pre-release (`0.2.0a1`) containing the working CLI and `--demo` simulator.
* **Never Reuse `FreeScope` on GitHub:** After renaming the repo to `AlligatorDan/MetriDeck`, never create a new repo named `FreeScope` under the same account (*"If you do, redirects to the renamed repository will no longer work"* — [GitHub Docs](https://docs.github.com/en/repositories/creating-and-managing-repositories/renaming-a-repository)).
* **Zero Backwards-Compatibility Shims:** The project is pre-beta (`0` external users). Do **not** add deprecated `freescope` import aliases, fallback `%LOCALAPPDATA%\FreeScope` migrations, or legacy CLI wrappers.

### Phase 0 Execution Tasks
* **[P0.1] GitHub & Git Remote**
  * Rename GitHub repository `AlligatorDan/FreeScope` -> `AlligatorDan/MetriDeck`.
  * Update local git remotes and all hardcoded repo URLs in `README.md`, `CONTRIBUTING.md`, `pyproject.toml` (`[project.urls]`), `.github/`, and `docs/`.
* **[P0.2] Package Layout & `pyproject.toml` Entry Points**
  * Rename `src/freescope/` -> `src/metrideck/` and `launch_freescope.pyw` -> `launch_metrideck.pyw` (update all internal imports and `tests/`).
  * Update `pyproject.toml`:
    * `name = "metrideck"`
    * Update description/keywords with explicit electronics test-equipment disambiguation.
    * Move `xlsxwriter` out of `[gui]` into core dependencies or a `[report]` extra so headless report generation requires zero `PySide6` (Invariant #1).
    * Register pytest plugin under `[project.entry-points.pytest11]`: `metrideck = "metrideck.pytest_plugin"`.
    * Reserve `[project.entry-points."metrideck.drivers"]` for Phase 3 plugin discovery.
  * Preserve icon attribution in `NOTICE` while updating project name references.
* **[P0.3] Unify CLI Surface (Decision Locked)**
  * Collapse `freescope` + `freescope-cli` + `freescope-service` into a single `metrideck` executable, alongside `metrideck-gui` as a Windows `[project.gui-scripts]` launcher:
    * `metrideck` / `metrideck --demo` -> lazily imports `PySide6` and launches GUI.
    * `metrideck info`, `metrideck capture ...`, `metrideck check ...`, `metrideck log ...`, `metrideck service ...` -> runs headless CLI with zero Qt imports.
  * Ensure `python -m metrideck` works identically.
* **[P0.4] Runtime Paths, Service IPC & Diagnostics**
  * Migrate app storage/demo folders from `%LOCALAPPDATA%\FreeScope` directly to `platformdirs` (`appname="MetriDeck"` and `"MetriDeck Demo"`).
  * Rename background service identifiers, lockfiles, tray icon tooltips, Qt window titles, and environment variables (`FREESCOPE_*` -> `METRIDECK_*`).
  * Update `Help -> Copy diagnostics` output while preserving redaction of serial numbers, local paths, and service tokens.
* **[P0.5] Audit & Clean Sweep**
  * Run `git grep -i freescope` across the entire repo; zero stale matches should remain outside changelog/historical notes (if any).
  * Update `docs/metrideck-strategic-roadmap.md` and packaged offline User Guide.
* **[P0.6] Verification & Legitimate PyPI Claim**
  * Run full `pytest` suite (including `--fake` and `pytester` plugin tests).
  * Test clean installation in two fresh virtual environments:
    1. Headless: `pip install .` -> verify `metrideck --fake info` and `metrideck --fake capture` succeed with `PySide6` absent.
    2. Desktop: `pip install ".[gui]"` -> verify `metrideck --demo` runs the full walkthrough cleanly.
  * Build (`python -m build`) and publish functional pre-release `0.2.0a1` to PyPI.

**Phase 0 Exit Criteria:** `git grep -i freescope` is clean; both headless and `[gui]` venv smoke tests pass; `pipx run --pip-args="--pre" metrideck --demo` installs and launches from PyPI.

---

## 4. Phased Execution Roadmap

### Where Things Stand (2026-12-27)

| Phase | Version | Status |
| --- | --- | --- |
| 1: Beta readiness, packaging & positioning | `v0.2.0` | ✅ Completed |
| 2: Meter workspace, Fluke expansion & OpenLCR | `v0.2.1`, 199C capture depth & Replay in `v0.3.1` | ✅ Completed |
| 3A: SCPI drivers, LAN scopes, storage & importers | `v0.3.0` | ✅ Completed, on simulators and sample files only |
| 3A follow-up: output control for supplies & loads | `v0.4.0` | ✅ Completed, on simulators only |
| 3B: Auxiliary bench I/O | `v0.5.0` | ✅ Completed (USB CLI readback on Mega & Nucleo; desktop & external-load checks open) |
| 4: Test workflows, live monitoring & reports | `v0.6.0` | Planned |
| 5: Bus decoders, handoff exports & MCP | `v0.7.0` | Planned |

**Bench checks still open** (each needs the instrument; a model moves to *Tested Hardware* only after its check):

* **A power supply or electronic load:** the [bench test](../CONTRIBUTING.md#a-real-supply-or-load) with `tools/bench_outputs.py`, starting with `--only look`. Do this before Phase 4 relies on supplies and loads.
* **A Siglent HD or Rigol DHO scope:** above all the trigger position with a delay and the 16-bit sample order ([known issues](known-issues.md#not-checked-on-a-real-instrument)).
* **A SCPI bench DMM** (OWON XDM1041 or Siglent SDM3045X).
* **FNIRSI LC1020E:** Auto-Stab keeps running after a **Screen BMP**.
* **I/O boards:** USB readback passed on the Mega (text and Modbus RTU) and Nucleo (text) on 2026-12-26. External LED, interruption and Pi Zero checks remain. Follow [`tools/io_boards`](../tools/io_boards/README.md), with the results in the [guide's tables](guides/bench-io.md#checked-on-the-bench). An LED in place of the relay is enough. Everything for it is ready:
  * As text boards (all three): `io try`, `instruments add` and `io status`; `io check`; whether it restarts when it is connected; the service killed; the board unplugged, or its network interrupted; the description file of another board.
  * As Modbus modules (the Mega over RTU, the Pi over TCP): the same, and an address that does not exist, a wrong `parity`, and a wrong `device_id`.

**Still to be decided by the owner:** whether an aborted test run uses the latched Safe State, as P4.1 says now, or an ordinary switch-off that the next run can follow at once. Needed before Phase 4 starts.

**Deferred on purpose:** ready-made packages of commands and matching firmware for common I/O boards (the user writes both in `v0.5.0`), a keypress or footswitch trigger for component batches, and `preserved()` for supplies and loads ([why](design/output-safety.md#deliberately-out-of-scope-preserved)). Smaller gaps are in the [known issues](known-issues.md).

---

### Phase 1: Beta Readiness, Packaging & Positioning (`v0.2.0`) — ✅ Completed
**Status:** Complete and tagged `v0.2.0` (Windows + Linux CI, release pipeline, README + demo GIF, `send2trash`/POSIX locking cleanup, and `docs/adr/001-meter-workspace.md` merged).

* **[P1.1] README & Positioning Rewrite**
  * Replace the single-model Hantek opening with unified multi-instrument bench automation + modern Windows 11 Fluke ScopeMeter alternative framing.
  * Add a ~20-second demo GIF at top of README (`Capture -> Find 10 us Glitch -> Export Excel Report`).
* **[P1.2] CI & Standalone Release Pipeline (GitHub Actions)**
  * Automate PyPI publishing on tagged releases and promote `pipx` / `uvx` as the primary zero-setup path for Python/technical users.
  * Build and attach a standalone Windows executable bundle (`.exe`/`.zip`) to GitHub Releases so non-Python users can run demo mode immediately (documenting unsigned Windows SmartScreen expectations unless code-signing is configured).
  * Run automated `--fake` `pytest` suite across **Windows and Linux** CI runners.
* **[P1.3] Remaining Cross-Platform Core Cleanup**
  * Replace Win32 Recycle Bin deletion with `send2trash`, ensure service single-instance locking supports POSIX (`fcntl`) alongside Windows (`msvcrt`), and verify OS-neutral background service startup/shutdown on Linux.
* **[P1.4] UI Boundary ADR**
  * Merge `docs/adr/001-meter-workspace.md` locking in **Option B (Data-Model Split: Waveforms + Meters feeding shared Log, Analyse, Library, and Report)** before starting Phase 2 UI code.

**Phase 1 Exit Criteria:** Standalone Windows beta bundle and PyPI `v0.2.0` live; Windows + Linux CI green; `001-meter-workspace.md` ADR merged.

---

### Phase 2: Unified Meter Workspace, Fluke Expansion & OpenLCR (`v0.2.1`) — ✅ Completed
**Status:** Complete on `main` (`56f766c`, `19b8586`, `d96336e`, `48fce02`), including full hardware-verified **Fluke 190-202 (`V11.46`)** integration (remote setup, Live streaming, Depth switcher, Replay, Cursors, dedicated 4 mm DMM input in Meters) and the **Scope-First Waveforms redesign** with Hantek-matched option-pill controls. See [`docs/release-notes.md`](release-notes.md) for full details.

* **[P2.1] Meter Workspace & Synchronized Logging**
  * Live high-visibility digital readout panel with native units, range/mode indicators, and live min/max/avg trend strips.
  * Unified logging engine supporting multi-instrument synchronized rows, configurable intervals/stop rules, CSV/Parquet backing, and Library integration.
* **[P2.2] Fluke ScopeMeter Expansion (120 & 190C Families)**
  * Generalize shared optical-serial protocol handling across Fluke `123/124/125` and `192C/196C/199C/215C/225C` (keeping explicit tested-firmware vs. protocol-compatible labels).
  * Support saved device memory recall, screen dumps, and min/max envelope capture.
  * Add simulated Fluke 199C alongside Fluke 123 in `--demo` mode.
  * **Follow-up (`446f1cb`, bench-verified on `V08.04`):** Fluke 199C capture depth (glitch detect off: up to 3,000 16-bit samples per input instead of 300 min/max pairs, labelled partial sweeps at slow timebases) and a **Replay** row on the 199C and 190-202 panels for capturing any of the meter's last 100 screens.
* **[P2.3] OpenLCR (`FNIRSI LC1020E`) Adapter & LCR Workflows**
  * Implement defensive USB-CDC serial driver (manual COM override, handshake/version check, simulated `FakeLCR`).
  * **Automated Frequency Sweeps:** Step through supported test frequencies (100 Hz – 100 kHz) and plot/export `C`/`L`/`R`/`Z` alongside `ESR`/`D`/`Q` vs. frequency.
  * **Component Batch Logging:** Trigger log rows on reading stabilization or with **Record Part** (`Part #1`, `Part #2`, ...; a keypress/footswitch trigger is deferred) with nominal/tolerance pass-fail columns exported to Library & Report.
* **[P2.4] Cross-Instrument Correlation**
  * Allow a meter reading threshold or anomaly (voltage sag, current spike, out-of-spec ESR) to bookmark a log row and/or trigger a synchronized scope capture saved under the same Library **Group** and exported together in **Report**.

**Phase 2 Exit Criteria:** Fluke logging, OpenLCR frequency sweeps, component batching, and cross-instrument trigger capture all execute end-to-end in `--demo`, CLI, Python API, and `pytest`, and export cleanly to `.xlsx`/CSV.

---

### Phase 3A: Multi-Vendor SCPI Drivers, Storage & Importers (`v0.3.0`) — ✅ Completed
**Status:** Complete on `main` (`cc18eb1`, `eb16426`, `4d60f69`). Implemented the SCPI driver & YAML profile foundation (OWON XDM1041, Siglent SDM3045X, OWON SPE6103, Siglent SPD3303X-E, Siglent SDL1020X-E), zero-driver LAN/TCP Siglent HD & Rigol DHO oscilloscope drivers with Desk Waveforms & BenchView integration, pluggable NPZ/Parquet/HDF5 `CaptureStore` with slice-on-read, and headless external capture importers (CSV dialects, Rigol `RG01` `.bin`, Tektronix `WFM#003`, Siglent raw `WAVEDESC`; legacy Rigol DS1000Z `.wfm` and Siglent USB `.bin` v1/v2/v4 explicitly rejected pending hardware fixtures). See [`docs/release-notes.md`](release-notes.md) for full details.
**Objective:** Eliminate single-scope + Zadig WinUSB lock-in, extend the existing multi-instrument service (`service/slots.py`) to mainstream SCPI instruments, and unlock large captures and external waveform evaluation.

* **[P3.1] Plugin & Declarative Profile Driver Layer**
  * Define formal capability protocols (`WaveformSource`, `ScalarMeter`, `LcrSweeper`, `SignalGenerator`, `PowerStimulus`, `ElectronicLoad`) and `metrideck.drivers` entry-point loading integrated with `service/slots.py`.
  * Implement declarative YAML/TOML SCPI profile loader with explicit support for **command pacing delays**, **response regex/unit parsing**, and **quirk scale transforms**.
  * Validate YAML profiles against representative desktop SCPI hardware:
    * *Bench DMMs:* **OWON XDM1041** (USB-serial + SCPI `FREQ` scaling quirk test) and/or **Siglent SDM3045X** (LAN SCPI, scales across SDM3055/3065X).
    * *Programmable DC Supplies (Stimulus):* **OWON SPE6103** (USB SCPI) and/or **Siglent SPD1305X / SPD3303X-E** (LAN SCPI + ~300 ms command settling delay test).
    * *Electronic Loads (Optional Stimulus):* **Siglent SDL1020X-E** (standard TCP SCPI; avoid UDP-only loads unless explicitly testing UDP transport).
* **[P3.2] Zero-Driver LAN/TCP Oscilloscope Support**
  * Add pure TCP socket / LXI SCPI drivers for:
    * **Siglent HD family** (`SDS802X HD` / `SDS804X HD`, sharing SCPI dialect across `SDS1000X HD`, `SDS3000X HD`, `SDS7000A`).
    * **Rigol DHO family** (`DHO802` / `DHO804` / `DHO900`, plus optional `DS1000Z`).
  * Support optional NI-VISA fallback alongside `pyvisa-py` for USBTMC devices so Windows users do not have to break vendor tools with Zadig unless desired.
* **[P3.3] Large-Capture Storage & External Importers**
  * Add **HDF5 / Parquet** storage backend for multi-megapoint captures (preventing CSV/Excel blowups on 8M–50M point records).
  * Add importers for Rigol/Siglent/Tektronix `.csv` and `.wfm` files into **Library -> Analyse -> Report** so users can evaluate analysis and reporting on existing captures immediately.

**Phase 3A Exit Criteria:** At least one Siglent HD or Rigol DHO scope runs over LAN with zero driver installation on Windows and Linux; at least one SCPI DMM and programmable DC supply run from YAML/TOML profiles; HDF5/Parquet storage and external `.csv`/`.wfm` importers pass end-to-end tests.

---

### Phase 3A Follow-Up: Output Control for Supplies & Loads (`v0.4.0`) — ✅ Completed (simulators only)
**Status:** Complete on `main` (PRs #1–#5). The first bench test on a real supply or load is still open; until then the profiles stay labelled protocol-compatible / untested. See [`docs/release-notes.md`](release-notes.md) for full details.
**Objective:** Make switching a supply or load dependable before Phase 3B and Phase 4 build on it.

* **Output engine in the service:** one controller at a time, OFF only once the instrument confirms it, clean-up after failed programs and restarts, and a latched Safe State. Checked against a written [fault model](design/output-safety.md#fault-model-what-the-rules-hold-against) in CI.
* **CLI, Python API, and desktop panel** on that one engine.
* **Bench test script:** `tools/bench_outputs.py` for the first run on real hardware.
* **Importers:** Teledyne LeCroy `.trc`, Rigol `RG03`, and the MSO5000's variant of `RG01`.
* **Reliability fixes:** captures, logs, and analysis results that could be lost, and imports with the wrong scale or time.

---

### Phase 3B: Auxiliary Bench I/O (`v0.5.0`) — ✅ Completed
**Objective:** Switch and read relays, fans, probes, and interlocks on any microcontroller, Raspberry Pi, or Modbus module, as dependably as supplies and loads.

**Status:** Complete on `main` (released as `v0.5.0`). Both parts are merged: text boards, Modbus RTU and TCP, the CLI, Python and `pytest`, and `metrideck safe` ([guide](guides/bench-io.md), [known issues](known-issues.md#io-boards)), plus the desktop **Supplies & Loads** and **I/O** tabs ([desktop guide](guides/desktop-supplies-io-and-safe-state.md)). USB-only CLI readback passed on the Arduino Mega 2560 (text and Modbus RTU) and STM32 Nucleo-F446RE (text); external loads, desktop hardware controls, and the Pi Zero remain on the open [bench-check list](#where-things-stand-2026-12-27).

**Design:** [auxiliary I/O and its controller](superpowers/specs/2026-12-23-aux-io-controller-design.md), approved 2026-12-23. **Plan:** [first part](superpowers/plans/2026-12-23-aux-io.md): text boards, Modbus, and `metrideck safe`. In short:

* **[P3.4] Description File per Board:** The user writes the firmware (or the program on a Pi) and a YAML file that says what to send, how to read the reply, and which value of each output is safe. Text over serial and TCP, and Modbus RTU/TCP. Every file gets a simulated board for `--fake`.
  * **Modbus:** The user gives the connection (IP address or serial settings, port, device id). MetriDeck does the whole transaction and logs every error in plain words.
* **A Controller of Its Own** in the background service, not the output engine for supplies and loads. One program controls a whole board; others may read it and make it safe. In general the same safety rules ([output safety](design/output-safety.md)); the design lists each difference.
* **Loss of Contact:** After `timeout_s` (set by the user, 2 s by default) everything is to be safe: by the board itself if its firmware has a timer for it (`keepalive`), otherwise by MetriDeck once there is contact again. Boards without a timer are allowed, and marked "stays on if this PC fails".
* **One Safe State for the Whole Bench** (`metrideck safe`): supplies, loads, and fans at once, everything else after them, 2 s at the latest. The same order when a program fails, and for programs that still run when the service stops. Supplies and loads that were left on on purpose stay on at a stop; whoever stops the service is told first (K46).
* **[P3.5] In the Desktop (second part):** built on 2026-12-26 after this [design](superpowers/specs/2026-12-26-desktop-io-and-supplies-design.md) and [plan](superpowers/plans/2026-12-26-desktop-io-and-supplies.md). In short:
  * An **I/O tab** for checking a setup and finding faults, one board at a time: controls for its outputs, its inputs, buttons for its commands, and beside them a terminal, or reading and writing registers for Modbus.
  * A **tab for supplies and loads**, whose panels were in **Meters** before. No panel is in two tabs ([ADR 001](adr/001-meter-workspace.md)).
  * **A popup when a script is using what you want to change:** wait, or stop the script.
  * A **Safe State** button for the whole bench, in sight on every tab.
  * The channels of a board in the **Log**, as columns and as triggers.
* **Not in this phase:** an editor for description files, repeated reads and macros in the terminal, typed commands for supplies and loads, firmware from MetriDeck, a protocol of our own, a MetriDeck program for the Pi, binary protocols other than Modbus ([planned features](planned-features.md)).

**Phase 3B Exit Criteria:** A text board over serial and one over TCP, and Modbus RTU and TCP, pass end-to-end tests through the background service, with safe values, loss of contact, and the bench-wide Safe State; the desktop part passes its tests; and at least one of the three real boards (Arduino Mega, STM32 Nucleo, Pi Zero) has passed `metrideck io check`. The other two stay on the list of open bench checks.

---

### Phase 4: Automated Test Workflows, Live Monitoring, Guards & Auto-Reporting (`v0.6.0`)
**Objective:** Turn MetriDeck into a complete multi-instrument + fixture-control board-test executive—authoring, running, monitoring, guarding, and auto-reporting full test suites across scopes, meters, LCRs, supplies/loads, and auxiliary I/O.

* **[P4.1] Declarative Workflow / Test-Plan Schema & Headless Runner**
  * Define versioned YAML/TOML test-plan schema (`*.metrideck.yaml`) separating:
    * **Bench Binding (Logical Roles):** Maps abstract roles (`rail_psu`, `main_scope`, `dmm_vout`, `lcr`, `fixture_io`) to physical or `--fake` instruments/channels so the same board test runs across different benches without editing steps.
    * **Ordered Steps & Sweeps:** Typed built-in actions (`set_output`, `wait_settle`, `capture_scope`, `measure_scope`, `measure_meter`, `lcr_sweep`, `log_window`, `set_digital`, `set_pwm`, `read_sensor`, `assert_io`, `wait_until` with mandatory `timeout_s`, `check_limit`, `check_mask`, `operator_prompt`, `python_hook`) plus deterministic parameter-sweep loops (e.g., input voltage / load current / thermal soak grids).
    * **Continuous Background `monitors`:**
      * *Fault/Interlock Guards:* Continuously poll temperature probes and digital interlocks throughout execution; trip immediately to safe-state teardown on over-temp, open thermocouple (`NaN`/`fault_open`), or open interlock, recording a typed trip reason (`THERMAL_TRIP`, `INTERLOCK_OPEN`, `SENSOR_FAULT`).
      * *Simple Threshold Rules:* Support deterministic threshold triggers (e.g., ramp `cooling_fan` PWM when `dut_heatsink_c` crosses configured bands) without embedding a full PID loop.
    * **Supplies & Loads in a Run:** Steps switch them only through the output engine from `v0.4.0`. The run is the one program in control, each ON names the settings it expects, and teardown switches off what the run switched on. A guard trip or an abort uses Safe State, which stays latched until a person re-enables the instrument.
    * **Explicit Failure Policies:** Per-step `on_fail` (`stop`, `continue`, `retry(n)`, `skip_to_teardown`), `timeout_s`, and guaranteed asymmetric safe-state `teardown` (Invariant #7).
  * Expose via `metrideck run plan.yaml --uut SN-001 [--fake]` (CI exit codes `0`/`1`/`2`), Python API, and `pytest` integration (with JUnit XML export).
* **[P4.2] Simulated Fault Injection for Safe-State Verification**
  * **Starting point:** simulated supplies and loads already take scripted faults in MetriDeck's own tests (`src/metrideck/outputs/sim.py`): ignored and late commands, lost and garbled replies, a slow relay, front-panel changes, and another unit at the same address. Still missing are a public way to script them from `pytest` or a test plan, and the electrical faults below.
  * Extend `--fake` instruments and I/O nodes with scriptable fault triggers (*"Faults happen on schedule. A real supply does not trip its overvoltage protection on demand; a virtual one trips at a virtual time you pick, so a safe-state test is a few lines of pytest"* — [Galois Labs, Oct 2026](https://galoislabs.ai/blog/edgesim-open-source-bench-simulator)):
    * PSU OVP/OCP trip, instrument comms timeout, out-of-spec measurement, mid-step operator abort.
    * Open thermocouple (`fault_open`/`NaN`), simulated thermal runaway crossing guard limits, interlock opening mid-step, and lost contact with an I/O board, with and without a timer of its own. Simulated temperatures that follow load and fan speed belong here too, as the guards need them.
* **[P4.3] Golden-Waveform Mask Testing**
  * Add `check_mask(channel, reference_npz, tol_v=..., tol_t=...)` usable both standalone and as a workflow step.
  * Auto-generate failure overlay PNGs highlighting out-of-mask regions whenever a mask check fails.
* **[P4.4] Workflow Authoring & Live Execution Monitor GUI (Run Tab)**
  * **Structured Workflow Builder:** Form- and list-based editor for adding, reordering, parameterizing, and editing data-driven limits on typed steps—round-tripping cleanly to git-friendly YAML (no opaque binary plans, no node-graph bloat).
  * **Live Execution Monitor:** UUT serial/metadata entry, step-by-step live status badges (`PENDING` / `RUNNING` / `PASS` / `FAIL` / `SKIPPED`), inline measured values vs. limits (`VOUT = 3.301 V [3.20..3.40 V] PASS`), live trace/sweep preview of the active step, interactive modal dialogs for `operator_prompt` steps (*"Move probe to TP4 and click Continue"*), and a prominent **Pause / Emergency Abort (Safe-Stop)** control.
  * **Live Bench & Aux I/O Strip:** Displays active guard status, live probe temperatures, relay states, and fan PWM duty alongside step verdicts, plus manual safe-state controls once a run pauses or aborts.
  * **Library Run History:** Group all captures, meter logs, LCR sweeps, and auxiliary telemetry generated during a test run under one `RunRecord` indexed by UUT serial number and overall verdict.
* **[P4.5] Automatic Multi-Format Test Reports (HTML / PDF / Excel / JSON)**
  * Trigger automatic report generation at workflow completion (configurable on all runs or fail-only):
    * **Self-Contained HTML (and optional PDF):** Single-file artifact embedding UUT metadata, instrument/node inventory and firmware versions, executive PASS/FAIL summary table, per-step limit checks, synchronized auxiliary telemetry plots (temperature/fan duty vs. time), anomaly jump tables, mask-failure overlays, and LCR/rail sweep charts (no Excel required).
    * **Excel (`.xlsx`) + Raw Archive:** Summary sheet + linked CSV/Parquet/NPZ artifacts for deep offline engineering review.
    * **Machine-Readable JSON + JUnit XML:** For CI pipelines and external yield/trend tracking.

**Phase 4 Exit Criteria:** A full multi-instrument board test workflow (PSU rail step -> relay mux -> settle/thermal wait -> scope ripple capture + mask check -> DMM rail reading -> OpenLCR check -> active thermal/interlock guards -> asymmetric safe-state teardown) authors cleanly in YAML or GUI, streams live progress and Aux I/O telemetry in the Run Monitor, survives injected electrical/thermal/watchdog faults into verified safe states, and auto-generates HTML, Excel, JSON, and JUnit XML reports in both GUI and headless CLI/`pytest` modes.

---

### Phase 5: Bus Decoders, Handoff Exports & Agent (MCP) Integration (`v0.7.0`)
**Objective:** Add high-value embedded debugging tools and safe AI-agent control on top of MetriDeck's validated instrument, I/O, and workflow engine.

* **[P5.1] Lean Pure-Python Bus Decoders & Handoff Export**
  * Add lightweight decoders for **UART, I2C, SPI, CAN, and Modbus RTU** integrated with **Analyse -> Find events** (framing errors, NACKs, CRC mismatches) and usable as workflow assertions.
  * Add `.sr` (sigrok) and `.vcd` export for handing complex captures to PulseView or `ngscopeclient`.
* **[P5.2] Thin MCP Server (`metrideck[mcp]`)**
  * Expose the existing stateful service and workflow engine—never raw SCPI—via Model Context Protocol tools: `capture`, `measure`, `find_events`, `lcr_sweep`, `log_snapshot`, `check_mask`, `read_io`, `validate_workflow`, and `run_workflow`.
  * Enforce `--fake` dry-run mode and explicit hardware-action confirmation/safe-state bounds so agents can compose and dry-run board test plans without energizing or damaging physical benches. Supplies and loads stay behind the output engine, with the same single control and latched Safe State as for any other program.

**Phase 5 Exit Criteria:** Serial bus decoding flags framing/CRC errors in Analyse and workflow checks; `.sr`/`.vcd` export opens cleanly in PulseView; `metrideck[mcp]` can author, validate, and execute a multi-step workflow safely against `--fake`.

---

## 5. Agent Implementation Checklist (Definition of Done)

Before marking any task complete, verify all applicable items:

- [ ] **Simulator First:** New hardware, I/O node, protocol, or workflow features include a deterministic `--fake` implementation (with fault-injection tests for stimulus, monitors, and safe-state teardown) that runs without physical hardware.
- [ ] **No GUI Leakage:** Core acquisition, sweep, logging, I/O bridge, workflow execution, DSP, and report logic have zero `PySide6` imports and remain installable via base `pip install metrideck`.
- [ ] **CLI & API Parity:** New capabilities are exposed in both the CLI (with strict exit codes: `0` pass, `1` fail, `2` error) and the Python API.
- [ ] **Asymmetric Safe-State & Sensor-Fault Tested:** Every controllable output defines an explicit fault/teardown value (never blindly zeroed), a board that goes safe by itself is checked with `metrideck io check`, and open/disconnected sensors (`NaN`/`fault_open`/timeout) trigger deterministic faults rather than silently passing limit checks.
- [ ] **Output Engine Changes Run the Whole Fault Model:** any change in `src/metrideck/outputs` passes `tests/outputs/test_fault_model.py` with `METRIDECK_FAULTS=all` ([how](../CONTRIBUTING.md#non-hardware-suite-default)).
- [ ] **Transport & Hardware Hygiene:** Persistent serial handles respect `dtr`/`boot_delay_ms`, and only the background service opens an I/O board's port.
- [ ] **Unit & Metadata Fidelity:** Logged values, LCR sweeps, auxiliary sensor readings, workflow verdicts, and exports preserve explicit physical units (`V`, `A`, `Hz`, `F`, `H`, `Ohm`, `ESR`, `D`, `Q`, `degC`, `RPM`, `%`), limits, and UUT/instrument/firmware metadata.
- [ ] **Sanitized Diagnostics:** Any new connection, node, or driver error surfaces cleanly through `Help -> Copy diagnostics` without leaking serial numbers, local usernames/paths, or tokens.
- [ ] **Strict Hardware Labeling:** README and docs distinguish **Tested Hardware (exact model + firmware)** from **Protocol-Compatible / Untested** devices.