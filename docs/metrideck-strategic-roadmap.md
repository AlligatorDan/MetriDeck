# MetriDeck Strategic Roadmap & Agent Reference Plan

> **Purpose:** Authoritative product scope, architectural invariants, and phased roadmap for contributors and AI coding agents working on `AlligatorDan/MetriDeck`.
> **Current Baseline:** `v0.5.1` (MIT, Python 3.10 to 3.14, optional PySide6 `[gui]`, `[plot]`, `[fluke]`, `[io]`, `[parquet]`, and `[hdf5]` extras, background service, unified `metrideck` CLI, Python API, `pytest` plugin, built-in trigger-aligned simulator `--demo` / `--fake`).
> **Currently Tested Hardware:** Hantek DSO2D15 (`fw 3.0.0(230831.00)`), Fluke 123 (`V02.04`), Fluke 199C (`V08.04`), Fluke 190-202 (`V11.46`), and FNIRSI LC1020E (`OpenLCR v1.0.0` and `v1.1.2`) on Windows 11 (x64). The Arduino Mega 2560 and STM32 Nucleo-F446RE passed a [USB readback check](guides/bench-io.md#checked-on-the-bench) as I/O boards, without external loads.
> **Next Version:** [`v0.5.2`](#maintenance-release-v052), a maintenance release that needs Python 3.12 or newer. Phase 4 follows as `v0.6.0`.
> **Last reviewed:** 2026-12-29, against the [known issues](known-issues.md) and the current versions of all dependencies.

---

## 1. Strategic Positioning, Disambiguation & Non-Goals

### Core Identity (What MetriDeck Is)
An **MIT-licensed, Python-native multi-instrument bench automation, test-sequencing, logging, analysis, auxiliary I/O, and reporting suite** unifying oscilloscopes, handheld ScopeMeters, DMMs, LCR meters, programmable DC supplies/loads, and microcontroller/Pi fixture I/O under one headless-first architecture (`GUI` + `CLI` + `Python API` + `pytest` + `--fake` simulator).

### Naming Rules (Mandatory Metadata Hygiene)
An unrelated physical exhibit manufacturer launched a trade-show booth structure under the same spelling (*"Metrideck™ is Agam's new patent pending double-deck system"* — [Agam, Sept 2026](https://www.agam.com/introducing-metrideck-rethinking-whats-possible-with-double-deck-exhibits/)).
* **Rule:** Every public metadata string (GitHub description, PyPI summary, README H1/subtitle, docs headers) must explicitly anchor `MetriDeck` to **electronics test instrumentation** (e.g., *"Open-source Python bench suite for oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instrumentation, auxiliary fixture I/O, and automated hardware test workflows"*).
* **Former name:** never create a new GitHub repository named `FreeScope` under the same account (*"If you do, redirects to the renamed repository will no longer work"* — [GitHub Docs](https://docs.github.com/en/repositories/creating-and-managing-repositories/renaming-a-repository)), and add no compatibility code for the old name.
* **One executable:** everything is a subcommand of `metrideck`, which runs without Qt; `metrideck-gui` is only the Windows launcher.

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
   * **Known gap:** the Library and the Excel report have no `PySide6` imports, but live in `metrideck.desk`, and the CLI builds a report only for LCR sweeps and batches. P4.0 closes this.
2. **No UI Tab Duplication (Locked by ADR 001):** Resolved in [`docs/adr/001-meter-workspace.md`](adr/001-meter-workspace.md) as **Option B (Data-Model Split)**:
   * **Waveforms** holds bench oscilloscopes (and borrows a ScopeMeter's single live panel on demand for waveform captures) using the Scope-First Canvas layout (top instrument pill strip, wide waveform canvas, collapsible right-hand inspector).
   * **Meters** holds the live watch deck, Fluke ScopeMeters (including dedicated 4 mm DMM mode on `190-2ch`), and OpenLCR sweeps/batches.
   * Both feed one shared **Log**, **Analyse**, **Library**, and **Report** pipeline.
   * *Forbidden:* Duplicating a meter's panel or worker across both tabs.
3. **5-Archetype Hardware Contract:** Validate the driver layer across five distinct hardware archetypes before accepting broad community profiles. As of 2026-12-28, archetypes 2 and 3 are proven on real instruments, 1 over USB only, 5 by USB readback only, and 4 not at all:
   1. USB / LAN Bench Oscilloscope (Hantek DSO2D15 -> Siglent HD / Rigol DHO LAN SCPI)
   2. Optical-Serial Handheld ScopeMeter (Fluke 120 / 190C series)
   3. Frequency-Sweep LCR Meter (OpenLCR on FNIRSI LC1020E)
   4. Standard SCPI Bench DMM / Stimulus (OWON XDM1041, Siglent SDM3045X, OWON SPE6103, Siglent SPD3303X-E, Siglent SDL1020X-E via YAML profile)
   5. Auxiliary Bench I/O (any microcontroller or Raspberry Pi with the user's own firmware or program, and Modbus RTU/TCP modules, each through a description file)
4. **Hybrid Driver Layer with Quirk Hooks:**
   * **Python Plugin Drivers** (`pyproject.toml` `entry_points` under `metrideck.drivers`) for stateful, binary, or non-standard protocols: Hantek USB, Fluke optical serial, OpenLCR, and Rigol/Siglent waveform transfers.
   * **Declarative YAML/TOML Profiles** for simple SCPI or text-serial DMMs, programmable DC supplies/loads, and auxiliary I/O (text commands or Modbus RTU/TCP). Profiles **must** support real-world firmware quirk fields—specifically per-command settling/pacing delays (e.g., Siglent SPD series needing ~300 ms delays after SCPI output toggles) and field scale/transform hooks (e.g., OWON XDM1041 SCPI `FREQ` scaling bug).
5. **Defensive Isolation for Moving-Target Firmware (OpenLCR):**
   * OpenLCR is still a beta and changes quickly: `v1.0.0` came out on 2026-11-09 and `v1.1.2` on 2026-12-23, with new serial commands, reworked range switching and a changed `CAL:DUMP?` reply. MetriDeck has been checked on both. Its source code is announced as *"Coming later"* ([Merulab OpenLCR](https://merulab.com/projects/openlcr)), and the USB ID may change with it.
   * **Rule:** Never bind device discovery solely to OpenLCR's current generic USB VID/PID. Always support explicit manual COM/serial port selection, probe/version handshake verification, and strict response parsing.
6. **Cross-Platform Hygiene:** Avoid Windows-only runtime assumptions (`%LOCALAPPDATA%`, Win32 Recycle Bin calls, `.pyw`-only launches). Use `platformdirs`, `send2trash`, and OS-neutral subprocess/service handling so Linux/macOS HIL `pytest` runners work cleanly. CI covers Windows and Linux; macOS is untested.
7. **Guaranteed Asymmetric Safe-State & Watchdog Semantics (Workflows & Aux I/O):**
   * Every automated workflow must enforce `setup -> steps -> teardown` where `teardown` **always executes** (*"Cleanup that always runs. Outputs disabled, loads disconnected, even when a step throws"* — [TestFlow](https://testflowinc.com/blog/test-sequencer-comparison)) on normal exit, step failure, monitor trip, timeout, disconnect, or operator abort.
   * **Asymmetric Safe States:** Every controllable output must declare an explicit per-channel safe state (e.g., power relay `OPEN`, cooling fan `100%` on thermal fault—never assume `0` is safe).
   * **One Path to Supplies and Loads:** Every program, workflow, and GUI control switches supplies and loads through the output engine (`src/metrideck/outputs`) in the background service, never over a connection of its own. Its rules and fault model are in [`docs/design/output-safety.md`](design/output-safety.md). Auxiliary I/O has a controller of its own (`src/metrideck/auxio`, Phase 3B).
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

## 3. Where Things Stand

As of 2026-12-29. **Next version: `v0.5.2`, with Python 3.12 as its oldest supported version.**

| Version | What | Software | On real hardware |
| --- | --- | --- | --- |
| `v0.2.0` to `v0.5.1` | [Released phases](#released-phases) | ✅ Released | Partly, see below |
| **`v0.5.2`** | [Maintenance: current versions and known issues](#maintenance-release-v052) | **Next** | Fluke 190-202 and 199C, and the I/O boards with current cores |
| `v0.6.0` | [Phase 4: test workflows, live monitoring & reports](#phase-4-automated-test-workflows-live-monitoring-guards--auto-reporting-v060) | Planned | On the instruments already tested first |
| `v0.7.0` | [Phase 5: bus decoders, handoff exports & MCP](#phase-5-bus-decoders-handoff-exports--agent-mcp-integration-v070) | Planned | - |

### Released Phases

The details are in the [release notes](release-notes.md); the former task lists are in the git history of this file.

| Phase | Version | What it brought | On real hardware |
| --- | --- | --- | --- |
| 0 and 1: Rename, packaging & positioning | `v0.2.0` | The name MetriDeck, CI on Windows and Linux, PyPI, the standalone Windows bundle, [ADR 001](adr/001-meter-workspace.md) | Not needed |
| 2: Meter workspace, Fluke expansion & OpenLCR | `v0.2.1`, `v0.3.1` | **Meters** tab, synchronized logs, Fluke 199C and 190-202 with capture depth and Replay, LCR sweeps and batches, a capture triggered by a meter | ✅ Checked |
| 3A: SCPI drivers, LAN scopes, storage & importers | `v0.3.0` | Driver plugins and YAML profiles, Siglent HD and Rigol DHO over LAN, Parquet and HDF5, importers for other makers' files | ❌ None: simulators and sample files only |
| 3A follow-up: output control | `v0.4.0` | The [output engine](design/output-safety.md) for supplies and loads, with a latched Safe State | ❌ None: simulators only |
| 3B: Auxiliary bench I/O | `v0.5.0` | [I/O boards](guides/bench-io.md) over text and Modbus ([design](superpowers/specs/2026-12-23-aux-io-controller-design.md)), one Safe State for the whole bench, and the **I/O** and **Supplies & Loads** tabs ([design](superpowers/specs/2026-12-26-desktop-io-and-supplies-design.md)) | 🟡 USB readback from the CLI on Mega & Nucleo |
| Maintenance | `v0.5.1` | No wrong numbers or false passes without a word, Python 3.14 | ✅ OpenLCR `v1.1.2`. The rest with simulators only |

### Open Bench Checks

**The main risk:** two released phases have never met a real instrument. Each check below needs the instrument, and a model moves to *Tested Hardware* only after its check. In order of what they hold up:

1. **I/O boards:** USB readback passed on the Mega (text and Modbus RTU) and Nucleo (text) on 2026-12-26, `io check` included. Still open: an external LED in place of a relay, switch-off timed by a clock, the service killed, the cable pulled, whether the board restarts when it is connected, the desktop **I/O** tab with **Check board…**, and everything on the Pi Zero (text and Modbus TCP). Follow [`tools/io_boards`](../tools/io_boards/README.md), with the results in the [guide's tables](guides/bench-io.md#checked-on-the-bench).
2. **A power supply or electronic load:** the [bench test](../CONTRIBUTING.md#a-real-supply-or-load) with `tools/bench_outputs.py`, starting with `--only look`. Needed before any workflow may be called tested with a supply or load.
3. **A Siglent HD or Rigol DHO scope:** above all the trigger position with a delay and the 16-bit sample order ([known issues](known-issues.md#not-checked-on-a-real-instrument)).
4. **A SCPI bench DMM** (OWON XDM1041 or Siglent SDM3045X).

### Decisions by the Owner

* **2026-12-28, aborted runs:** a guard trip and **Emergency Abort** use the latched Safe State, as somebody should look first. A failed step or a normal stop is an ordinary switch-off that the next run can follow at once.
* **2026-12-29, versions:** MetriDeck moves to current, fully supported versions of Python and of all other languages, frameworks and tools. **Python 3.12 is the next minimum.**
* **2026-12-29, order:** a second maintenance release, `v0.5.2`, comes before Phase 4. It brings the versions up to date and resolves known issues.
* **2026-12-29, review before `v0.5.2`:** everything it found goes into this one release. `lcr batch` ends with exit code 1 if a part failed. MetriDeck asks before it closes while the Hantek generator is on, and before a changed limit starts a new LCR batch. Live on a LAN scope goes on when its tab is left. The checks on the real Fluke meters come last.

**Deferred on purpose:** ready-made packages of commands and matching firmware for common I/O boards (the user writes both), a keypress or footswitch trigger for component batches, and `preserved()` for supplies and loads ([why](design/output-safety.md#deliberately-out-of-scope-preserved)). More ideas without a date are in the [planned features](planned-features.md).

---

## 4. What Comes Next

### Maintenance Release (`v0.5.2`)
**Objective:** Current, fully supported versions of everything MetriDeck is built on, and the [known issues](known-issues.md) resolved that could spoil a result or stand in the way of Phase 4, with what the review of 2026-12-29 found. No new features. State of the versions below: 2026-12-29.

**Python versions:**

| | `v0.5.1` | `v0.5.2` |
| --- | --- | --- |
| **Oldest supported** | 3.10 | **3.12** ([security fixes until October 2028](https://peps.python.org/pep-0693/)) |
| **Main version** (development, Windows bundle) | 3.10 | 3.14, then 3.15 once `h5py` has a package for it |
| **Newest supported** | 3.14 | 3.15 ([security fixes until October 2031](https://peps.python.org/pep-0790/)), without the `[hdf5]` extra until then |

Python 3.10 has had no security updates since October 2026, 3.11 gets its last ones in [October 2027](https://peps.python.org/pep-0664/), and current NumPy already needs 3.12. Ubuntu 24.04 (3.12) and Debian 13 (3.13) keep working with the Python they come with. On an older Python, `pip` goes on installing `v0.5.1`.

**First part: current versions**

* **[M1] GitHub Actions:** move to the current major versions: `checkout` v7, `setup-python` v7, `upload-artifact` v7, `download-artifact` v8 and `action-gh-release` v3. The ones in use were written for Node 20, which GitHub [removed in September 2026](https://github.blog/changelog/2026-09-24-node-20-is-no-longer-available-in-github-actions/); they still run, but on Node 24 and with a warning. The release workflow changes too, so try it without publishing first.
* **[M2] Python:** change `requires-python`, the classifiers, CI, the bundle and the docs together, as in the table above.
* **[M3] Python packages:**
  * State the oldest version of each package that MetriDeck really works with, and test with exactly those in one CI job. Most have no lower limit today, and CI only ever sees the newest.
  * Move `pymodbus` (tests only) from 3.12 to the current 3.17. Its interface changes between versions, so the test server has to be adapted.
  * Check `pyserial` on Python 3.15. Its last release, 3.5, is from 2020, and every Fluke, OpenLCR and serial I/O connection depends on it. If it stops working, a replacement goes behind the existing transport layer.
* **[M4] Board programs:** build the example sketches with the current Arduino AVR core (1.8.8) and STM32 core (3.1.0, a new major version since 2.x), write the versions used in [`tools/io_boards`](../tools/io_boards/README.md), and repeat `metrideck io check` on the Mega and the Nucleo.
* **[M5] Staying current:** Dependabot opens grouped monthly pull requests for GitHub Actions and Python packages, and CI judges them. The rule for Python: add a new version once the dependencies have packages for it, and drop an old one in the next release after it has less than a year of security fixes left.

**Second part: known issues,** in this order:

* **[M6] What Phase 4 needs for a verdict:**
  * *Checks that pass by mistake (K70 to K72, K87):* missed runts, a level that is never reached, an old PASS after **Clear**, and limits that are not a number.
  * *LAN scopes (K7 to K10, K73, K76):* a capture says whether the scope really triggered, its settings belong to it, nobody else changes them meanwhile, and a channel that is off is refused.
  * *Signal generator (K11 to K13, K83, K89):* it goes off after an interrupted run, also after a lost connection, and the screen shows its real state. It is the only stimulus checked on the bench so far.
* **[M7] Wrong or missing without a word:**
  * *Imports (K58 to K60):* repeated channel numbers, unknown units and digital channels that were left out.
  * *Meters, logs, analysis and reports (K61 to K66, K78 to K82, K85, K86, K90 to K97).* K61 and K81 change how rise and fall time are measured, so results can differ from `v0.5.1`: say so in the release notes.
  * *Simulators (K67, K68):* a query they do not know gets no answer, as on the instrument, so a misspelt command fails in the tests and not on the bench.
* **[M8] Desktop, command line and I/O boards:**
  * *Desktop:* the **Safe State** button works while an older question is open (K57), the closing questions and the frozen window (K14, K15), a question before closing while the generator is on (K103), an offer to switch off a supply or load that is removed (K20), the fields and the **Override** of the LAN scopes (K74, K75, K84), and a settings file that is never lost (K77).
  * *Command line and pytest:* exit codes that mean what the guide says (K88, K102), and a test that says so if the scope was not restored (K98).
  * *I/O boards and instrument list:* inputs that were never read (K41), Linux port names (K44), and a wrong hint of `instruments add` (K45).
* **[M9] The small findings** listed at the end of the [known issues](known-issues.md#small-findings-of-2026-12-29).
* **[M10] Missing tests:** 166 deliberate mistakes were put into copies of the code. Of the 24 most important ones, 21 went unnoticed. Add tests above all for supply limits close to the limit, the rules of an LCR batch, the scaling of Rigol and Tektronix data, and units. Take over the random test with several programs at once (K69).

**Last, on the bench:** a short check of the Fluke 190-202 and 199C for K85 and K86, and the I/O boards from M4.

**Not in this release:** 18 entries are by design (K16, K17, K21 to K25, K32, K34, K36, K38, K40, K46, K50, K53, K55, K56, K101). The other 20 were not chosen, as they need an unusual situation, only cost time, have no clean fix, or are gaps in messages (K18, K19, K26 to K28, K30, K31, K33, K35, K37, K42, K43, K47 to K49, K51, K52, K54, K99, K100). They stay in the [known issues](known-issues.md); Phase 4 deals with K18.

**Exit Criteria:** CI is green on Python 3.12, on the newest supported version, and with the oldest stated packages; no workflow warns about an outdated action; every issue of M6 to M9 is fixed with a test and removed from the known issues; the deliberate mistakes of M10 are noticed; the two Fluke meters have passed their check; the I/O boards have passed `metrideck io check` with the current cores.

---

### Phase 4: Automated Test Workflows, Live Monitoring, Guards & Auto-Reporting (`v0.6.0`)
**Objective:** Turn MetriDeck into a complete multi-instrument + fixture-control board-test executive—authoring, running, monitoring, guarding, and auto-reporting full test suites across scopes, meters, LCRs, supplies/loads, and auxiliary I/O.

**Build order.** Each step is usable by itself, and the first two need no GUI:

1. **P4.0**, then **P4.1** with **P4.2**: the headless runner on simulators, with its faults, and JSON and JUnit XML results.
2. **P4.5:** HTML and Excel reports from the `RunRecord`.
3. **P4.3:** mask testing, as a function first and then as a step.
4. **P4.4:** the Run tab, last, once the plan format has settled.

If `v0.6.0` gets too large, it can be released after step 2, and the rest follow as `v0.6.x`.

* **[P4.0] What Has to Be Right First**
  * **The fixes in M6 of `v0.5.2`:** captures that can carry a verdict, and a generator that goes off. Phase 4 does not start without them.
  * **Only outputs under the engine:** a plan that switches a supply or load from a plugin driver (K18) is refused before it starts.
  * **Reports and Library out of the desktop package:** move the Qt-free core of `metrideck.desk.report` and `metrideck.desk.library` into packages of their own, with a CLI command for any saved record (Invariant #1).
* **[P4.1] Declarative Workflow / Test-Plan Schema & Headless Runner**
  * Define versioned YAML/TOML test-plan schema (`*.metrideck.yaml`) separating:
    * **Bench Binding (Logical Roles):** Maps abstract roles (`rail_psu`, `main_scope`, `dmm_vout`, `lcr`, `fixture_io`) to physical or `--fake` instruments/channels so the same board test runs across different benches without editing steps.
    * **Ordered Steps & Sweeps:** Typed built-in actions (`set_output`, `set_generator`, `wait_settle`, `capture_scope`, `measure_scope`, `measure_meter`, `lcr_sweep`, `log_window`, `set_io`, `run_io`, `read_io`, `assert_io`, `wait_until` with mandatory `timeout_s`, `check_limit`, `check_mask`, `operator_prompt`, `python_hook`) plus deterministic parameter-sweep loops (e.g., input voltage / load current / thermal soak grids). The I/O steps take the channel names, values and units of the board's description file, as `metrideck io set`, `run` and `read` do.
    * **Continuous Background `monitors`:**
      * *Fault/Interlock Guards:* Continuously poll temperature probes and digital interlocks throughout execution; trip immediately to safe-state teardown on over-temp, a sensor fault (`open`, `range`, `stale`), lost contact with a board, or an open interlock, recording a typed trip reason (`THERMAL_TRIP`, `INTERLOCK_OPEN`, `SENSOR_FAULT`).
      * *Simple Threshold Rules:* Support deterministic threshold triggers (e.g., ramp `cooling_fan` PWM when `dut_heatsink_c` crosses configured bands) without embedding a full PID loop.
    * **Supplies & Loads in a Run:** Steps switch them only through the output engine from `v0.4.0`. The run is the one program in control, each ON names the settings it expects, and teardown switches off what the run switched on. A guard trip or an **Emergency Abort** uses Safe State, which stays latched until a person re-enables the instrument. A failed step or a normal stop is an ordinary switch-off, so the next run can start at once.
    * **Explicit Failure Policies:** Per-step `on_fail` (`stop`, `continue`, `retry(n)`, `skip_to_teardown`), `timeout_s`, and guaranteed asymmetric safe-state `teardown` (Invariant #7).
  * Expose via `metrideck run plan.yaml --uut SN-001 [--fake]` (CI exit codes `0`/`1`/`2`), Python API, and `pytest` integration (with JUnit XML export).
* **[P4.2] Simulated Fault Injection for Safe-State Verification**
  * **Starting point:** simulated supplies and loads (`src/metrideck/outputs/sim.py`) and simulated I/O boards (`src/metrideck/auxio/sim.py`) already take scripted faults in MetriDeck's own tests: ignored, late and lost commands, lost and garbled replies, a slow relay, front-panel changes, a board that restarts, hangs or loses its cable, and stuck outputs. Still missing are a public way to script them from `pytest` or a test plan, and the electrical faults below.
  * Extend `--fake` instruments and I/O nodes with scriptable fault triggers (*"Faults happen on schedule. A real supply does not trip its overvoltage protection on demand; a virtual one trips at a virtual time you pick, so a safe-state test is a few lines of pytest"* — [Galois Labs, Oct 2026](https://galoislabs.ai/blog/edgesim-open-source-bench-simulator)):
    * PSU OVP/OCP trip, instrument comms timeout, out-of-spec measurement, mid-step operator abort.
    * Open thermocouple (`open`), simulated thermal runaway crossing guard limits, and an interlock opening mid-step. Simulated temperatures that follow load and fan speed belong here too, as the guards need them.
* **[P4.3] Golden-Waveform Mask Testing**
  * Add `check_mask(channel, reference_npz, tol_v=..., tol_t=...)` usable both standalone and as a workflow step. The alignment at the trigger is the same as for reference-trace overlays ([planned features](planned-features.md)); build it once.
  * Auto-generate failure overlay PNGs highlighting out-of-mask regions whenever a mask check fails.
* **[P4.4] Workflow Authoring & Live Execution Monitor GUI (Run Tab)**
  * **Structured Workflow Builder:** Form- and list-based editor for adding, reordering, parameterizing, and editing data-driven limits on typed steps—round-tripping cleanly to git-friendly YAML (no opaque binary plans, no node-graph bloat).
  * **Live Execution Monitor:** UUT serial/metadata entry, step-by-step live status badges (`PENDING` / `RUNNING` / `PASS` / `FAIL` / `SKIPPED`), inline measured values vs. limits (`VOUT = 3.301 V [3.20..3.40 V] PASS`), live trace/sweep preview of the active step, interactive prompts for `operator_prompt` steps (*"Move probe to TP4 and click Continue"*), and a prominent **Pause / Emergency Abort (Safe-Stop)** control. An `operator_prompt` must never hold up **Safe State**.
  * **Live Bench & Aux I/O Strip:** Displays active guard status, live probe temperatures, relay states, and fan PWM duty alongside step verdicts, plus manual safe-state controls once a run pauses or aborts.
  * **Library Run History:** Group all captures, meter logs, LCR sweeps, and auxiliary telemetry generated during a test run under one `RunRecord` indexed by UUT serial number and overall verdict.
* **[P4.5] Automatic Multi-Format Test Reports (HTML / PDF / Excel / JSON)**
  * Trigger automatic report generation at workflow completion (configurable on all runs or fail-only):
    * **Self-Contained HTML (and optional PDF):** Single-file artifact embedding UUT metadata, instrument/node inventory and firmware versions, executive PASS/FAIL summary table, per-step limit checks, synchronized auxiliary telemetry plots (temperature/fan duty vs. time), anomaly jump tables, mask-failure overlays, and LCR/rail sweep charts (no Excel required).
    * **Excel (`.xlsx`) + Raw Archive:** Summary sheet + linked CSV/Parquet/NPZ artifacts for deep offline engineering review.
    * **Machine-Readable JSON + JUnit XML:** For CI pipelines and external yield/trend tracking.

**Phase 4 Exit Criteria:**

* **On simulators:** A full multi-instrument board test workflow (PSU rail step -> relay mux -> settle/thermal wait -> scope ripple capture + mask check -> DMM rail reading -> OpenLCR check -> active thermal/interlock guards -> asymmetric safe-state teardown) authors cleanly in YAML or GUI, streams live progress and Aux I/O telemetry in the Run Monitor, survives injected electrical/thermal/watchdog faults into verified safe states, and auto-generates HTML, Excel, JSON, and JUnit XML reports in both GUI and headless CLI/`pytest` modes.
* **On the bench:** One plan runs on real, already tested instruments (Hantek with its generator, a Fluke or the OpenLCR, and an I/O board), passes, and goes safe when it is aborted and when the board is unplugged. Supplies and loads are called tested only after their own bench test.

---

### Phase 5: Bus Decoders, Handoff Exports & Agent (MCP) Integration (`v0.7.0`)
**Objective:** Add high-value embedded debugging tools and safe AI-agent control on top of MetriDeck's validated instrument, I/O, and workflow engine.

* **[P5.1] Lean Pure-Python Bus Decoders & Handoff Export**
  * Add lightweight decoders for **UART, I2C, SPI, CAN, and Modbus RTU** integrated with **Analyse -> Find events** (framing errors, NACKs, CRC mismatches) and usable as workflow assertions.
  * The decoders and exports need nothing from Phase 4 except the workflow assertions, so they can be brought forward.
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
- [ ] **Asymmetric Safe-State & Sensor-Fault Tested:** Every controllable output defines an explicit fault/teardown value (never blindly zeroed), a board that goes safe by itself is checked with `metrideck io check`, and open/disconnected sensors (`open`/`range`/`stale`/timeout) trigger deterministic faults rather than silently passing limit checks.
- [ ] **Output Engine Changes Run the Whole Fault Model:** any change in `src/metrideck/outputs` passes `tests/outputs/test_fault_model.py` with `METRIDECK_FAULTS=all` ([how](../CONTRIBUTING.md#non-hardware-suite-default)).
- [ ] **Transport & Hardware Hygiene:** Persistent serial handles respect `dtr`/`boot_delay_ms`, and only the background service opens an I/O board's port.
- [ ] **Current, Supported Versions:** A new dependency, CI action or tool starts at its current version, is still maintained, and has packages for every Python version MetriDeck supports, from 3.12 on.
- [ ] **Unit & Metadata Fidelity:** Logged values, LCR sweeps, auxiliary sensor readings, workflow verdicts, and exports preserve explicit physical units (`V`, `A`, `Hz`, `F`, `H`, `Ohm`, `ESR`, `D`, `Q`, `degC`, `RPM`, `%`), limits, and UUT/instrument/firmware metadata.
- [ ] **Sanitized Diagnostics:** Any new connection, node, or driver error surfaces cleanly through `Help -> Copy diagnostics` without leaking serial numbers, local usernames/paths, or tokens.
- [ ] **Strict Hardware Labeling:** README and docs distinguish **Tested Hardware (exact model + firmware)** from **Protocol-Compatible / Untested** devices.
