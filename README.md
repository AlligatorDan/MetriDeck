# MetriDeck

<img src="https://raw.githubusercontent.com/AlligatorDan/MetriDeck/main/docs/images/metrideck-icon.png" alt="MetriDeck icon" width="112" align="right">

**Open-source Python bench automation suite for electronics test instrumentation** — unify bench oscilloscopes, **Fluke ScopeMeters**, **OpenLCR impedance bridges**, SCPI multimeters, programmable DC supplies/loads, relays and sensors on your own I/O boards, synchronized logging, waveform analysis, `pytest` board verification, and Excel reporting under one headless-first architecture (`GUI` + `CLI` + `Python API` + `pytest` + `--demo` / `--fake` simulator).

- **Multi-vendor oscilloscopes & zero-driver LAN support:** Drive **Hantek DSO2D15** over USB alongside zero-driver TCP/LXI drivers for **Siglent HD** (`SDS800X/1000X/3000X HD`) and **Rigol DHO** (`DHO800/900`), plus external capture importers (Rigol/Siglent/Tektronix/European CSV, Rigol `RG01`/`RG03` `.bin`, Tektronix `:WFM#003`, Siglent `WAVEDESC`, Teledyne LeCroy `.trc`).
- **Modern Windows 11 & Linux Fluke ScopeMeter control:** Drive **Fluke 123**, **Fluke 199C**, and **Fluke 190-202 (Series II)** ScopeMeters (plus protocol-compatible siblings) without legacy Windows XP/7 FlukeView Forms — live readings, dedicated 4 mm DMM input, saved memory recall, TrendPlot downloads, monochrome & full-color `FBRLE2D` screenshots, and verified setup control.
- **OpenLCR & declarative SCPI instruments:** Automate **FNIRSI LC1020E (OpenLCR)** 100 Hz–100 kHz impedance sweeps and PASS/FAIL component batching, plus declarative YAML SCPI profiles and Python entry-point plugins (`metrideck.drivers`) for bench DMMs, DC power supplies, and electronic loads.
- **Careful with live outputs:** Supplies and loads go through one output engine in the background service. An output counts as OFF only once the instrument has confirmed it, what a crashed script switched on is switched off, and **Safe State** locks everything off until you re-enable it. Tested on simulators only so far.
- **Your own I/O boards & bench-wide Safe State:** Relays, fans, probes and switches on an Arduino, an STM32, a Raspberry Pi or a Modbus RTU/TCP module, described in a short YAML file. The same safety rules hold, one red **Safe State** button (or `metrideck safe`) shuts down every supply, load and board in order, and the desktop has dedicated **Supplies & Loads** and **I/O** tabs with a live terminal and Modbus register inspector. [USB bench checks](docs/guides/bench-io.md#checked-on-the-bench) cover CLI readback on a Mega 2560 and Nucleo-F446RE.
- **Test plans (new, not checked on a real bench yet):** A board test as a YAML file: supplies, loads, I/O boards, scope captures, readings with limits, sweeps, and guards that make the whole bench safe if it gets too hot or a lid is opened. `metrideck run plan.yaml` carries it out on your instruments, after it has said what it will switch, switches everything off however it ends, and gives a report as a web page or Excel file, and JSON and JUnit XML for CI. With `--fake` it runs on simulators; `--sim` adds a board that reads what you say, and fails on schedule; `--check` finds mistakes without opening an instrument; `run_plan` does the same from Python and `pytest`. [Guide and examples](docs/guides/test-plans.md)
- **Headless-first & scalable:** Zero-`PySide6` core (`metrideck` CLI, Python API, `pytest` plugin, Excel reports), pluggable **NPZ / Parquet / HDF5** capture storage with slice-on-read, cross-instrument correlation logging, and Windows + Linux CI.

![MetriDeck demo walkthrough: Waveforms -> Meters & OpenLCR -> Supplies & Loads -> I/O Boards -> Safe State -> Analyse & Excel Report](docs/images/metrideck-demo-walkthrough.gif)

- **Latest release:** `v0.6.0` · **Platforms:** Python 3.12 to 3.15 on Windows 11 (x64) & Linux · **License:** MIT ([Icon notice](NOTICE))
- **Links:** [Release notes](docs/release-notes.md) · [Desktop Supplies, I/O & Safe State](docs/guides/desktop-supplies-io-and-safe-state.md) · [I/O Boards](docs/guides/bench-io.md) · [Strategic Roadmap](docs/metrideck-strategic-roadmap.md) · [Known issues](docs/known-issues.md) · [Plugin & Driver Guide](docs/guides/writing-drivers-and-plugins.md)

---

## Hardware support status

MetriDeck strictly separates **hardware-verified** instruments from **protocol-compatible / untested** drivers and profiles (`metrideck drivers list` displays the same status at runtime).

### Tested hardware

| Instrument | Connection | Verified Firmware / Highlights |
| --- | --- | --- |
| **Hantek DSO2D15** | USB (WinUSB) | Firmware `3.0.0(230831.00)` — 2 ch, 4k–8M deep memory, AWG/ARB/mod/burst, 13 trigger modes |
| **Fluke 123** | Optical Serial | Firmware `V02.04` — live readings, traces, min/max, TrendPlot, screenshots, verified setup writes |
| **Fluke 199C** | Optical Serial | Firmware `V08.04` — waveforms up to 3,000 16-bit samples per input (glitch detect off), `RP` replay, `R1`/`R2` readings, TrendPlot + recording guard, register 15 AUTO exit |
| **Fluke 190-202** (`fluke190-2ch`) | USB VCP | Firmware `V11.46` — 2-ch waveforms (`300`/`3k`/`10k`/`30k`), `R1`–`R4` slots, 4 mm DMM (11 modes), 23 writable settings, `RP` replay, color `FBRLE2D` screenshots |
| **FNIRSI LC1020E (OpenLCR)** | USB-CDC Serial | Firmware `OpenLCR v1.0.0` and `v1.1.2` — 100 Hz–100 kHz sweeps, component batching, BMP screen capture |

### Protocol-compatible / untested hardware

Built against published vendor SCPI/protocol specifications and verified against deterministic loopback simulators (`--fake`). If you own one of these, please send a [hardware verification report](https://github.com/AlligatorDan/MetriDeck/issues/new?template=hardware_verification.yml): a failure is as useful as a pass. For a supply or load, `tools/bench_outputs.py` walks you through [a bench test](CONTRIBUTING.md#a-real-supply-or-load).

| Instrument / Family | Model ID(s) | Connection | Notes |
| --- | --- | --- | --- |
| **Siglent HD Oscilloscopes** (`SDS802X/804X HD`, shared dialect across `SDS1000X/3000X HD`, `SDS7000A`) | `siglent-sds800x-hd`, `siglent-sds802x-hd` | LAN TCP (`5025`) / VISA | Zero-driver TCP SCPI; `WAVEDESC` + chunked `:WAV:DATA?` + `:WAV:INT` thinning |
| **Rigol DHO Oscilloscopes** (`DHO802`, `DHO804`, `DHO900`) | `rigol-dho800`, `rigol-dho802` | LAN TCP (`5555`) / VISA | Zero-driver TCP SCPI; IEEE 488.2 block reads with STOP-and-restore capture |
| **Hantek 2C42 / 2C72 / 2D42 / 2D72** with the open firmware [hantek2xx2-fw](https://github.com/anarsoul/hantek2xx2-fw) | `hantek-2xx2` | USB-Serial | Handheld scope and multimeter; not with Hantek's own firmware. The generator is not controlled. USB is not isolated from the inputs ([guide](docs/guides/cli-and-python-api.md#hantek-2c2d-handhelds-with-hantek2xx2-fw)) |
| **OWON XDM1041** (Bench DMM) | `owon-xdm1041` | USB-Serial (`115200`) | Bundled YAML profile with conditional `V3.0–V3.8` `FREQ` 1000× quirk fix |
| **Siglent SDM3045X** (`SDM3055`/`3065X` DMM) | `siglent-sdm3045x` | LAN TCP (`5025`) | Bundled YAML profile |
| **OWON SPE6103** (DC Power Supply) | `owon-spe6103` | USB-Serial (`115200`) | Bundled YAML profile with setpoint limits, readback verify & Safe State |
| **Kiprim DC310S** (DC Power Supply) | `kiprim-dc310s` | USB-Serial (`115200`) | Bundled YAML profile with setpoint limits, readback verify & Safe State |
| **Siglent SPD3303X-E** (`SPD3303X` DC PSU) | `siglent-spd3303x` | LAN TCP (`5025`) | Bundled YAML profile with 300 ms relay settle delay & `SYST:STAT?` bitmask; CH3 cannot report its state, so you confirm it is off |
| **Siglent SDL1020X-E** (`SDL1030X-E` DC Load) | `siglent-sdl1020x` | LAN TCP (`5025`) | Bundled YAML profile (`CC`/`CV`/`CR`/`CP` modes, limits & Safe State) |
| **OWON OEL3015** (DC Load) | `owon-oel3015` | USB-Serial (`115200`) | Bundled YAML profile (`CC`/`CV`/`CR`/`CP` modes, limits & Safe State); may have to be put in remote mode first |
| **Fluke 124 / 125** | `fluke124`, `fluke125` | Optical Serial | Shares Fluke 120 serial protocol |
| **Fluke 192C / 196C / 215C / 225C** | `fluke192c`, `fluke196c`, `fluke215c`, `fluke225c` | Optical Serial | Shares Fluke 190C protocol & TrendPlot guard |
| **Fluke 190 Series II (4-ch)** | `fluke190` | Simulator only | 4-channel protocol support (`METRIDECK_FAKE_FLUKE190=4`); not addable until hardware-verified |
| **Auxiliary I/O Boards** (Arduino, STM32, Raspberry Pi, Modbus RTU/TCP) | User YAML (`archetype: io`) | USB-Serial / RS-485 / TCP | USB-only CLI readback passed on Mega 2560 (text & Modbus RTU) and Nucleo-F446RE (text); external loads, Pi Zero & desktop hardware controls still open ([details](docs/guides/bench-io.md#checked-on-the-bench)) |

---

## Quick start (under 30 seconds, no hardware required)

### 1. Run immediately via `uvx` or `pipx`

```powershell
# Full desktop demo (simulated scope, meters, OpenLCR, supply, load & I/O boards)
uvx --from "metrideck[gui]" metrideck --demo
# Or with pipx:
pipx run --spec "metrideck[gui]" metrideck --demo

# Headless CLI on the built-in simulator (zero PySide6)
uvx metrideck --fake info
```

### 2. Standalone Windows bundle (no Python required)

Download the latest **`MetriDeck-*-win64.zip`** from [GitHub Releases](https://github.com/AlligatorDan/MetriDeck/releases), extract it, and double-click **`Run-MetriDeck-Demo.bat`** (or run `MetriDeck.exe`). The beta zip is unsigned, so Windows SmartScreen may ask you to click **More info → Run anyway** (verify against `SHA256SUMS.txt`).

### 3. Standard `pip` install

```powershell
python -m pip install "metrideck[gui,fluke]"     # Desktop UI + serial meters
python -m pip install metrideck                  # Headless CLI, Python API, pytest & Excel reports
```

| Optional extra | Adds |
| --- | --- |
| `[gui]` | PySide6 + pyqtgraph desktop app & system tray |
| `[fluke]` | `pyserial` for Fluke ScopeMeters, OpenLCR, and serial SCPI instruments |
| `[io]` | `pyserial` for I/O boards on a serial port (boards on the network need nothing extra) |
| `[plot]` | `matplotlib` for CLI `--plot` and failed `pytest` PNG artifacts |
| `[parquet]` | `pyarrow` for Apache Parquet capture & log storage (auto-used above 1M pts) |
| `[hdf5]` | `h5py` for chunked HDF5 deep-capture storage with slice-on-read (not on Python 3.15 yet) |

Launch the desktop app with `metrideck` (or `metrideck --demo`, `python -m metrideck`, or `metrideck-gui`). Hantek DSO2D15 on Windows requires a one-time WinUSB install via Zadig; LAN scopes and serial instruments need no driver swap (see [Hardware Setup & Troubleshooting](docs/guides/troubleshooting-and-service.md)).

---

## Desktop app overview

MetriDeck has eight tabs ([ADR 001](docs/adr/001-meter-workspace.md)). The red **Safe State** button at the top right is in sight on all of them (`Ctrl+F12`, also while a question is open): it switches every supply, load and I/O board off in order (supplies, loads and fans first, relays after). See **[Desktop Supplies, I/O & Safe State](docs/guides/desktop-supplies-io-and-safe-state.md)** for a full walkthrough.

- **Waveforms (`Ctrl+1`):** Bench oscilloscopes (**Hantek DSO2D15**, **Siglent HD**, **Rigol DHO**, **Hantek 2C/2D** with hantek2xx2-fw) with a Scope-First Canvas layout (top instrument pill strip, collapsible right-hand inspector, **+ Math** `M1`–`M4` channels, draggable **A**/**B** cursors, **Scope view / Fit signals**) plus **All instruments** for parallel **Capture all**.
- **Meters (`Ctrl+2`):** Dedicated workspace for **Fluke ScopeMeters**, **OpenLCR**, **SCPI bench DMMs** and the multimeter of a **Hantek 2C/2D** handheld beneath a configurable **Live Watch Deck** (presets, adjustable columns, sparklines, **Live All**, plus optional supply/load tiles), saved memory recall, impedance sweeps, and component batch grading.
- **Supplies & Loads (`Ctrl+3`):** Every power supply and electronic load on one page, with its settings, readouts, switches, and **Confirm OFF** for unreportable channels. If a script controls the one you want to change, MetriDeck asks whether to wait for it or to stop it.
- **I/O (`Ctrl+4`):** One of your [I/O boards](docs/guides/bench-io.md) at a time: switches, input fields and readouts for what its description file names, buttons for its commands, **Check board…** timeout verification, and a live terminal beside them (register/coil read & write for Modbus, plus **Open a port…** without a description file).
- **Log (`Ctrl+5`):** Multi-instrument synchronized CSV/Parquet logging of scopes, meters, supplies, loads and I/O boards, with **Correlation triggers** (`>`, `<`, `outside`, and `is` for the named values of a board) that bookmark events or trigger synchronized scope captures into one Library group.
- **Analyse (`Ctrl+6`):** Run **Measurements**, **Statistics** (period jitter, widths, duty, histogram), **Find events** (pulses, gaps, runts, outside limits, period outliers), and **Spectrum** (peaks + THD) on saved or imported captures.
- **Report (`Ctrl+7`):** Export formatted Excel workbooks (`.xlsx`) with **Summary**, **Chart data**, LCR sweep log-X charts, PASS/FAIL batch tables, and correlated logs (auto-capping raw CSV dumps above 500k points while linking full-resolution Parquet/HDF5 files).
- **Library (`Ctrl+8`):** Manage captures, find logs, LCR sweeps and batches, and reports, edit names/notes inline, open external `.npz`/`.parquet`/`.h5` captures (**Open capture…**), or import third-party scope files (**Import…**, `Ctrl+I`).

![MetriDeck capturing a simulated waveform and zooming in on a 10 us glitch](docs/images/metrideck-demo-glitch.png)

![The Meters tab with the configurable live watch deck and Fluke 123 panel](docs/images/metrideck-demo-instruments.png)

![The Supplies & Loads tab with a simulated supply and load: switches, readouts and settings](docs/images/metrideck-demo-supplies.png)

![The I/O tab with a simulated board: its outputs, inputs and commands, and the terminal beside them](docs/images/metrideck-demo-io.png)

---

## CLI, Python API & `pytest` at a glance

```powershell
# Simulated scope capture, event search & pluggable Parquet storage
metrideck --fake capture --out sim --format parquet
metrideck find ch1 pulses width_lt=400u --from sim.parquet

# SCPI drivers, bench DMMs, power supplies, I/O boards & external waveform import
metrideck drivers list
metrideck meter read owon-xdm1041 --fake
metrideck psu set siglent-spd3303x --channel CH1 --voltage 5.0 --current 0.5 --on --fake
metrideck io set fixture dut_power on --fake       # control a YAML-described I/O board
metrideck safe                                     # every supply, load & I/O board safe in order
metrideck import bench_capture.wfm --name "3V3 Rail" --storage parquet
metrideck report "3V3 Rail" --out reports          # an Excel report of any saved record
```

```python
from metrideck import Scope, import_capture, load_capture_data

with Scope.open(fake=True) as scope, scope.preserved():
    scope.ch1.set(enabled=True, scale=2, offset=0, coupling="DC")
    scope.timebase.scale = 500e-6
    cap = scope.capture()
    scope.check(1, "freq", 990, 1010)
```

```python
# pytest board test (`pytest test_board.py --metrideck-fake`)
def test_clock_and_rail(scope, instrument):
    scope.ch1.set(scale=2)
    scope.check(1, "freq", 990, 1010)
    assert instrument("fluke123").readings(["A.main"])["A.main"] is not None
```

### Power supplies and loads

```python
from metrideck import open_instrument

with open_instrument("siglent-spd3303x", fake=True) as psu:
    psu.apply_output("CH1", volts=3.3, amps=0.5, on=True)   # set, read back, then switch on
    print(psu.read_output("CH1"))
    psu.safe_state()                                        # every output off, with a result for each
```

- Register a real one once: `metrideck instruments add siglent-spd3303x --address tcp://192.168.1.50:5025`.
- One program at a time is in control. Others can read the instrument and switch it off.
- If a script crashes or is interrupted, what it switched on is switched off. If it closes properly, its outputs stay as they are.
- After a Safe State nothing is switched on again until somebody re-enables it, for example with `metrideck psu rearm`.
- `metrideck safe` does that for every supply, load and I/O board at once.

The full rules, and what software cannot promise, are in [Outputs and safe state](docs/guides/cli-and-python-api.md#outputs-and-safe-state).

> [!WARNING]
> **Software cannot guarantee that an output is off.** Use a hardware cut-off for anything that could cause harm.

---

## Adding your own instrument (YAML profiles & Python plugins)

Add support for a new SCPI bench DMM, power supply, or electronic load **without writing Python** by dropping a `format: 1` YAML profile into `%APPDATA%\MetriDeck\profiles\` (Windows) or `~/.config/MetriDeck/profiles/` (Linux) — or publish a full Python driver package via `[project.entry-points."metrideck.drivers"]`.

See the complete **[Writing Instrument Drivers & Plugins Guide](docs/guides/writing-drivers-and-plugins.md)** for the full YAML schema, quirk hooks (`settle_ms`, conditional `idn_match` scaling, `bitmask` decoding, `safe_state`), capability protocols, and `--fake` testing steps.

To switch a relay or read a probe on **your own Arduino, STM32 or Raspberry Pi**, describe it in a file of the same folder: see **[I/O boards](docs/guides/bench-io.md)**.

---

## Documentation & guides

| Guide / Document | Contents |
| --- | --- |
| **[Desktop Supplies, I/O & Safe State](docs/guides/desktop-supplies-io-and-safe-state.md)** | The **Supplies & Loads** (`Ctrl+3`) and **I/O** (`Ctrl+4`) tabs, live terminal & Modbus registers, **Open a port…**, script **Wait / Stop**, bench-wide **Safe State**, logging boards, and safe closing |
| **[I/O boards](docs/guides/bench-io.md)** | Relays, fans and sensors on your own Arduino, STM32, Raspberry Pi or Modbus module: the YAML description file, firmware timer contract, `metrideck io`, and USB bench results |
| **[Test plans](docs/guides/test-plans.md)** | Board tests as YAML files: roles, steps, limits, sweeps, guards, simulated boards with faults, `run_plan` for Python and `pytest`, two examples |
| **[Writing Drivers & Plugins](docs/guides/writing-drivers-and-plugins.md)** | Declarative YAML SCPI profiles, quirk hooks, and Python `metrideck.drivers` plugins |
| **[CLI, Python API & `pytest` Reference](docs/guides/cli-and-python-api.md)** | Full CLI command table, `Scope`/LAN scope/storage/importer APIs, deep capture, errors, `pytest` fixtures |
| **[Fluke ScopeMeters & OpenLCR](docs/guides/fluke-and-openlcr.md)** | Fluke 123 / 199C / 190-202 setup, register 15 AUTO exit, capture depth & replay, simulated 4-ch 190, OpenLCR sweeps & batches |
| **[Logging, Storage & Importers](docs/guides/logging-storage-and-importers.md)** | `metrideck log`, correlation triggers, TrendPlot `--log`, NPZ/Parquet/HDF5 storage, third-party importers |
| **[Service, Setup & Troubleshooting](docs/guides/troubleshooting-and-service.md)** | Background service locks, Hantek WinUSB install & rollback, failure recovery, uninstall, firmware quirks |
| **[Release Notes](docs/release-notes.md)** | Changelog for `v0.6.0`, `v0.5.2`, `v0.5.1`, `v0.5.0`, `v0.4.0`, `v0.3.1`, `v0.3.0`, `v0.2.1`, and `v0.2.0` |
| **[Output Safety](docs/design/output-safety.md)** | What MetriDeck promises about switching supplies and loads, and the faults it is tested against |
| **[Known Issues](docs/known-issues.md)** | Open gaps and what has not been checked on real instruments |
| **[Hardware Notes](docs/hardware-notes.md)** | Bench-observed firmware behavior for Hantek DSO2D15, Fluke 123 / 199C / 190-202 and the LC1020E with OpenLCR `v1.1.2` |
| **[Strategic Roadmap](docs/metrideck-strategic-roadmap.md)** | Multi-instrument architecture, invariants, and upcoming milestones (`v0.6.x`: the rest of Phase 4, Workflows) |
| **[Contributing](CONTRIBUTING.md)** | Editable dev installs, test suites, and building release wheels |
