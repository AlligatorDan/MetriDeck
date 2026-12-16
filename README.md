# MetriDeck

**Open-source Python bench automation suite for electronics test instrumentation** — unify bench oscilloscopes, **Fluke ScopeMeters (120 & 190C families)**, **OpenLCR impedance bridges (FNIRSI LC1020E)**, synchronized multi-instrument logging with cross-instrument correlation, waveform analysis, `pytest` board verification, and Excel reporting under one headless-first architecture (`GUI` + `CLI` + `Python API` + `pytest` + `--demo` / `--fake` simulator).

- **Modern Windows 11 & Linux Fluke ScopeMeter control:** Drive **Fluke 123**, **Fluke 199C**, and **Fluke 190-202 (Series II)** ScopeMeters (plus protocol-compatible 124/125, 192C/196C/215C/225C, and 2-channel 190 Series II siblings) without legacy Windows XP/7 FlukeView Forms — live readings, saved memory recall, TrendPlot downloads, monochrome & full-color `FBRLE2D` screenshots, decoded settings, and multi-instrument logging.
- **OpenLCR (FNIRSI LC1020E) automation:** Live digital readouts, automated 100 Hz–100 kHz impedance frequency sweeps with log-frequency charts, component batch PASS/FAIL logging, BMP screen dumps, and cross-instrument correlation triggers.
- **Budget-scope automation & reporting:** Automate captures, deep-memory glitch/spectrum/jitter analysis, `pytest` pass/fail checks, optional Apache Parquet log export (`metrideck[parquet]`), and formatted `.xlsx` + CSV engineering reports instead of one-off vendor panels.
- **Headless-first & cross-platform:** Zero-`PySide6` core (`metrideck` CLI, Python API, `pytest` plugin, Excel reports) with `platformdirs`, `send2trash`, and POSIX/Windows service locking — tested on Windows 11 and Linux CI.

![MetriDeck demo walkthrough: Waveforms -> Meters & OpenLCR -> Find 10 us Glitch -> Export Excel Report](docs/images/metrideck-demo-walkthrough.gif)

### Hardware support status

| Instrument | Status | Verified Firmware / Notes |
| --- | --- | --- |
| **Hantek DSO2D15** (USB) | **Tested Hardware** | Firmware `3.0.0(230831.00)` (other DSO2000 models and firmware versions are untested) |
| **Fluke 123** (Optical Serial) | **Tested Hardware** | Firmware `V02.04` (see [Fluke 123 ScopeMeter](#fluke-123-scopemeter)) |
| **Fluke 199C** (Optical Serial) | **Tested Hardware** | Firmware `V08.04` (see [Fluke 199C](docs/hardware-notes.md#fluke-199c-scopemeter)) |
| **Fluke 190-202** (`fluke190-2ch`, USB VCP) | **Tested Hardware** | Firmware `V11.46` — 2-ch waveforms (300 min/max, 3,000/10,000 16-bit normal/Full, 30,000 ScopeRecord), 4 configurable reading slots (`R1`–`R4`, 18 kinds), dedicated 4 mm DMM input (11 functions), 23 writable setup controls (direct AUTO exit, fast USB `PS`, BWL, 1-2-4 timebase, cursors), `RP` 100-frame replay, TrendPlot + recording guard, full-color `FBRLE2D` screenshots (see [Fluke 190-202](docs/hardware-notes.md#fluke-190-202-scopemeter-190-series-ii-2-channels)) |
| **FNIRSI LC1020E (OpenLCR)** (USB-CDC) | **Tested Hardware** | Firmware `OpenLCR v1.0.0` (`115200 8N1 DTR=True`; sweeps, component batching, BMP screen capture) |
| **Fluke 124 / 125** | **Protocol-Compatible / Untested** | Shares Fluke 120 serial protocol; explicitly marked protocol-compatible (not hardware-verified) |
| **Fluke 192C / 196C / 215C / 225C** | **Protocol-Compatible / Untested** | Shares Fluke 190C serial protocol & TrendPlot guard; explicitly marked protocol-compatible (not hardware-verified) |
| **Fluke 190 Series II (4-ch `fluke190`)** | **Protocol-Compatible / Untested** | 4-channel protocol support / `--fake` simulator only — unverified on physical 4-channel hardware; excluded from physical instrument list (see [A simulated Fluke 190](#a-simulated-fluke-190)) |

- **Platforms:** Python 3.10+ on Windows 11 (x64) and Linux (automated `--fake` CI across Windows and Linux runners).
- **Status:** `v0.2.0` beta release · [Strategic Roadmap](docs/metrideck-strategic-roadmap.md) · [ADR 001: Meter Workspace Boundary](docs/adr/001-meter-workspace.md)

The MetriDeck waveform icon was created by Patrick Murray and may be used and redistributed with attribution. [Icon notice](NOTICE)

---

## Try without hardware (under 30 seconds)

Explore the full multi-instrument desktop app, CLI, and `pytest` plugin using MetriDeck's built-in trigger-aligned simulator — no oscilloscope, ScopeMeter, or USB driver required.

### 1. Zero-setup CLI / GUI via `uvx` or `pipx`

```powershell
# Desktop demo (simulated Hantek scope + Fluke 123)
uvx --from "metrideck[gui]" metrideck --demo
# Or with pipx:
pipx run --spec "metrideck[gui]" metrideck --demo

# Headless CLI on the built-in simulator (no PySide6)
uvx metrideck --fake info
```

### 2. Standalone Windows bundle (no Python required)

1. Download **`MetriDeck-0.2.0-win64.zip`** from the [GitHub Releases](https://github.com/AlligatorDan/MetriDeck/releases) page.
2. Extract the archive and double-click **`Run-MetriDeck-Demo.bat`** (or run `MetriDeck.exe --demo`).
3. **Unsigned Windows SmartScreen notice:** The `v0.2.0` beta bundle is unsigned, so Windows may display *"Windows protected your PC"*. Click **More info → Run anyway** to launch, and verify the archive checksum against `SHA256SUMS.txt` on the release page.

### 3. Standard `pip` install

```powershell
pip install "metrideck[gui]"   # Desktop GUI + CLI + Python API + pytest plugin
pip install metrideck          # Headless CLI + Python API + pytest + Excel reports (zero PySide6)
```

Or install from a release wheel: `python -m pip install "metrideck-0.2.0-py3-none-any.whl[gui]"`.

### Demo walkthrough

Launch `metrideck --demo` (if Windows cannot find `metrideck`, run `python -m metrideck --demo` or `python -m metrideck.desk --demo`).

The **Demo** window runs its own isolated simulated bench service — a simulated Hantek scope, Fluke 123, Fluke 199C, and FNIRSI LC1020E (OpenLCR) — and stores settings, captures, reports, and logs in a separate folder (Windows `%LOCALAPPDATA%\MetriDeck Demo`, Linux `~/.local/share/MetriDeck Demo`; override with `METRIDECK_DEMO_DIR`), leaving your normal library and hardware untouched.

Follow the walkthrough shown in the demo GIF above:
- In **Waveforms**, click **Capture** to save a simulated CH1 1 kHz square wave, or click **All instruments** and **Capture all** to record all waveform instruments together as one Library group.
- Switch to **Meters** to watch live readouts in the configurable top watch deck (presets, adjustable 2/3/4/Auto columns, **+ Add tile**, **Live All**), capture **Fluke 123** / **Fluke 199C** traces or scan saved memory registers, and run an **OpenLCR** 100 Hz–100 kHz sweep or component batch.
- Click **Open glitch sample** in the Demo toolbar.
- Open **Log**, tick readings (such as `fluke123:A.main` or `openlcr:primary`), optionally add a **Correlation trigger** to bookmark rows or trigger scope captures, set **Every** to `1 s` and **Stop** to `20 rows`, and click **Start**.
- In **Analyse → Find events**, choose **Pulses**, set **Narrower than** to `20u`, and click **Run**. Click the found 10 µs event row to jump straight to the pulse on the plot.
- Open **Report**, select **Demo glitch** (plus any saved LCR sweeps or batches), and click **Export** to create an Excel workbook (`.xlsx`) with charts and linked CSV files.

![MetriDeck displaying a simulated waveform after capture](docs/images/metrideck-demo-capture.png)

![MetriDeck zoomed in on the 10 microsecond pulse found in the glitch sample](docs/images/metrideck-demo-glitch.png)

### CLI and pytest without hardware

For a lightweight install without Qt/PySide6:

```powershell
pip install metrideck   # or: python -m pip install metrideck-0.2.0-py3-none-any.whl
metrideck --fake info
metrideck --fake capture --npz sim.npz --csv sim.csv
metrideck find ch1 pulses width_lt=400u --from sim.npz
```

---

## Install MetriDeck

### 1. Install the package

Install from PyPI or download the release wheel (`metrideck-0.2.0-py3-none-any.whl`) from the [GitHub Releases](https://github.com/AlligatorDan/MetriDeck/releases) page with the `gui` extra (add `plot` if you also want matplotlib PNG plots from the CLI or pytest, and `fluke` for optical-serial ScopeMeter support):

```powershell
python -m pip install "metrideck[gui,fluke]"
# or from the release wheel:
python -m pip install "metrideck-0.2.0-py3-none-any.whl[gui,fluke]"
```

> Developing from a Git checkout? See [CONTRIBUTING.md](CONTRIBUTING.md) for editable installs, running Windows/Linux tests, and building release artifacts.

### 2. Connect the oscilloscope and install WinUSB (Windows)

1. **Cable:** plug the scope's rear USB port **directly into the PC**. Connecting through a USB 2.0 hub can fail enumeration (Windows Code 43).
2. **Driver:** run [Zadig](https://zadig.akeo.ie). Under **Options**, tick **List All Devices**, pick **DSO2D15**, and install **WinUSB**.
3. **Verify:** run `metrideck info` in PowerShell. It should print the model, firmware, and current settings.

### 3. Launch MetriDeck

Start MetriDeck with:

```powershell
metrideck
```

If Windows cannot find `metrideck`, run `python -m metrideck` (add `--demo` for the simulator).

`metrideck` starts the background scope service automatically and opens the main window (you can also run `metrideck-gui` as the Windows consoleless launcher, `python -m metrideck.desk`, `launch_metrideck.pyw`, or **Open MetriDeck** from the service tray icon).

Inside MetriDeck:
- **Help → User guide** opens the packaged offline guide (works directly from an installed wheel).
- **Help → Copy diagnostics** copies the app version, connection/activity state, and last error category to the clipboard — with serial numbers, local paths, and service tokens omitted.

---

## Use the CLI or Python API

If you only need command-line tools, Python scripting, or `pytest` board tests (no desktop UI):

```powershell
python -m pip install metrideck                         # or metrideck-0.2.0-py3-none-any.whl
# optional matplotlib support for --plot and failed-test PNG artifacts:
python -m pip install "metrideck[plot]"                 # or metrideck-0.2.0-py3-none-any.whl[plot]
```

Quick check:

```powershell
metrideck --fake info                             # identity and settings on the simulator
metrideck measure ch1 freq vpp duty               # scope measurements
metrideck capture --npz run.npz --csv run.csv     # two-channel capture
metrideck check ch1 freq 990..1010                # pass/fail exit code (0 pass, 1 fail, 2 error)
```

If Windows cannot find `metrideck`, use `python -m metrideck` with the same arguments.

Quick Python example:

```python
from metrideck import Scope

with Scope.open() as scope:                 # Scope.open(fake=True) = simulator
    with scope.preserved():                 # restores everything changed in this block
        scope.ch1.set(enabled=True, scale=2, offset=0, coupling="DC")
        scope.timebase.scale = 500e-6
        scope.trigger.edge(source=1, level=2.5, slope="rise")
        cap = scope.capture()
        print(cap.ch1.freq(), cap.ch1.vpp())
        scope.check(1, "freq", 990, 1010)
```

---

## MetriDeck overview

MetriDeck has six tabs (see [ADR 001](docs/adr/001-meter-workspace.md)):

- **Waveforms:** bench oscilloscopes (**Hantek DSO2D15** + future SCPI scopes) and the bench-wide **All instruments** view. Configure channels, timebase, trigger, and generator, then click **Capture** (up to 8M points on one channel, with progress and **Cancel**) or **Live** (**Save current frame** saves without stopping Live). **Space** captures the page shown (in **Waveforms** or **Meters**), **Ctrl+Shift+R** reads settings or refreshes the active meter, and **L** (Live) is the Hantek's only; nothing fires on **All instruments**. Picking a **Fluke 123** or **Fluke 199C** (any ScopeMeter) in the **Waveforms** list, or its lane in **All instruments**, opens that meter right there in its waveform view: it is the same panel the **Meters** tab shows (one panel per meter), and **Meters** has it back, in the view it had there, as soon as you switch tabs. An **OpenLCR** row or lane jumps to it in **Meters**.
- **Meters:** dedicated workspace for **Fluke ScopeMeters** (`123/124/125`, `199C/192C/196C/215C/225C`, `190 Series II`) and **FNIRSI LC1020E (OpenLCR)** — zero duplication with **Waveforms**. Starts with a collapsible, configurable **Live Watch Deck** (default view presets, adjustable `Auto / 2 / 3 / 4` columns, **+ Add tile** grouped by meter and channel, rolling min/avg/max sparklines, and **Live All**) persisted in `metrideck.json`, above a slim meter selector bar and the active meter's full-width workbench (Fluke controls + saved memory recall, or OpenLCR live readout + frequency sweep + component batch grading). **Recall & capture** asks first, since recalling a register replaces the meter's setup: it saves a backup of the setup it had (in `setup-backups`, as settings writes do), and the traces it saves are a live capture under the recalled setup, not a waveform stored with the register. A register the meter refuses to show (the 199C's "invalid number of parameters") is listed as *not shown by the meter*, not dropped, and so is one a 199C does answer, since it answers with its live setup rather than the register's. When the recalled setup has an input off, only the inputs it has on are captured, and the panel says which one it left out; a capture that fails after the recall says the meter now has that register's setup and where the backup is.
- **Log:** tick readings across any mix of scopes, Fluke meters, and OpenLCR, optionally add **Correlation triggers** (`>`, `<`, `outside`) to bookmark rows and/or trigger synchronized scope captures into one Library group, set cadence and stop conditions, and press **Start**. Finished logs can also be exported to Apache Parquet via **Export Parquet…** (`pip install "metrideck[parquet]"`).
- **Analyse:** pick a capture and channel (its first entry is **Latest saved capture**; a record sent to Analyse from the Library or **Open .npz** stays selected while new captures are saved), then run **Measurements**, **Statistics**, **Find events** (pulses, gaps, runts, outside limits, period outliers), or **Spectrum** (THD uses the strongest spectral peak as its fundamental). Click any event row to jump to that event on the waveform. Results are saved with the capture. Meter captures keep their own units and A/B channel labels, and min/max captures draw as a band around the midpoint.
- **Report:** tick captures, **OpenLCR sweeps**, and **OpenLCR component batches** (correlated datalog CSVs referenced by a group are automatically included) and export an Excel report folder: `<name>.xlsx` with **Summary**, **Chart data**, LCR sweep log-X charts, PASS/FAIL batch tables, and correlated bookmark summaries, plus full-resolution CSV files. **Add whole group** ticks every capture and LCR run of a group at once.
- **Library:** browse captures, edit names and notes in place, delete to the Recycle Bin / Trash via `send2trash` (after confirmation), open external `.npz` files into Analyse, open exported report folders, or change storage folders. The **Group** column marks captures taken together by **Capture all** or correlated **Log** runs, and the **Timebase** column fills for Fluke captures too.

Beneath each waveform plot, the cursor readout tracks the draggable **A** and **B** cursors, the **Show** buttons toggle individual channels on or off, **+ Math** adds up to four math channels (**M1**–**M4**) per device, each computed from the inputs or an earlier math channel (add, subtract, multiply, divide, invert, absolute value, scale and offset, integrate, derivative, low-pass and high-pass filter), and **Scope view** / **Fit signals** switches between division and auto-fit vertical scaling. For a Fluke 123 capture, **Scope view** shows the meter's screen, including where the zero markers were. Math definitions persist per device and are saved with each capture; **Analyse** can edit them for one capture, and math channels can be used in Analyse, Excel reports and CSV exports.

The status bar shows the scope state: **green** = free, **amber** = in use by another program (**Ask to release** asks politely; **Override** asks first and takes the scope immediately), **red** = service stopped or scope disconnected (press **Capture** after reconnecting USB to resume). Scope settings are greyed out while a `share=True` script is connected.

- **Data folders:** `Documents\MetriDeck\captures`, `Documents\MetriDeck\reports` and `Documents\MetriDeck\logs` (follows OneDrive redirection).
- **Settings:** Windows `%APPDATA%\MetriDeck\metrideck.json`, Linux `~/.config/MetriDeck/metrideck.json` (override with `METRIDECK_DESK_CONFIG`). Switch Dark/Light theme under **View → Theme**.
- **Concurrent edits and cloud sync:** MetriDeck coordinates edits and deletions for each capture across instances on the same machine (using cross-platform Windows/POSIX file locking). If an operation reports a locked capture, let the other instance finish and retry. OneDrive and similar services synchronize files independently of MetriDeck — edit captures from one computer at a time and let both the `.npz` file and its `.json` sidecar finish syncing before editing on another machine.

---

## Python API reference

```python
from metrideck import Scope, CheckFailed

with Scope.open() as scope:                      # Scope.open(fake=True) = simulator
    print(scope.identity)

    with scope.preserved():                      # everything changed in here is put back afterwards
        scope.ch1.set(enabled=True, scale=2, offset=0, coupling="DC")   # returns the values the scope kept
        scope.timebase.scale = 500e-6
        scope.trigger.edge(source=1, level=2.5, slope="rise")

        scope.ch2.set(enabled=True, scale=0.5, offset=0)
        scope.gen.set("sine", freq=3e3, amplitude=2.0)
        scope.gen.enabled = True

        print(scope.measure(1, "freq", "vpp", "duty"))            # scope's own measurements
        print(scope.measure(2, "freq", "vrms", computed=True))    # computed from a capture

        cap = scope.capture()                    # fresh acquisition, both channels, same moment
        cap.ch1.time, cap.ch1.volts              # numpy arrays
        cap.ch2.freq(), cap.ch2.vpp(), cap.ch2.duty()
        cap.to_csv("run.csv"); cap.save("run.npz"); cap.plot("run.png")

        scope.check(1, "freq", 990, 1010)        # raises CheckFailed if out of limits or no signal

        # arbitrary waveform: one period, values -1..1, any length (resampled to the 4096 points
        # the scope needs); uploads into ARB slot 1-4 and selects it
        scope.gen.upload_arb(1, [1.0] * 25 + [-1.0] * 75)     # 25 % duty pulse
        scope.gen.set("arb1", freq=1e3, amplitude=2.0)       # amplitude is peak-to-peak
```

`preserved()` puts the generator's shape back, but an uploaded table stays in its slot.

### Triggers, acquisition, modulation and burst

```python
with Scope.open() as scope, scope.preserved():
    t = scope.trigger
    t.pulse(source=1, when="greater", width=400e-6, level=2.5)      # pulses wider than 400 us
    t.interval(source=1, edge="rising", when="greater", time=1.1e-3)  # a gap between edges > 1.1 ms
    t.timeout(source=1, polarity="positive", time=2e-3)              # stuck high for 2 ms
    t.slope_time(source=1, when="greater", time=20e-6, high=4, low=1)  # slow rising edges
    t.runt(source=1, polarity="positive", when="greater", time=1e-6, high=3, low=1)
    t.uart(source=2, condition="data", baud=9600, data=0x31, level=1.6)
    t.i2c(scl=1, sda=2, condition="data", address=0x50, data=[0x12])
    t.spi(clk=1, data_source=2, width=8, data=0xA5, mask=0xFF)
    t.can(source=1, condition="data_id", baud=500_000, id=0x123, data=[0xAB])
    t.lin(source=1, condition="id", baud=19200, id=33)
    t.video(source=1, standard="pal", sync="line", line=100)
    t.pattern(ch1="high", ch2="low")
    t.edge(source=1, level=2.5)              # back to edge (edge() always selects edge mode)
    t.holdoff = 1e-6
    t.sweep = "normal"                       # capture() raises NoTrigger if nothing matches in time
    cap = scope.capture(timeout_s=2)
    cap.ch1.trigger_index, cap.ch1.time_from_trigger    # trigger is the middle sample

    scope.acquire.set(type="average", count=16)          # normal | average | peak
    scope.ch1.set(bwlimit=True, invert=False)

    scope.gen.set("sine", 2e3, 2.0); scope.gen.enabled = True
    scope.gen.modulate("am", 200, depth=80)              # or ("fm", 100, deviation=500); wave="square"
    scope.gen.modulate_off()
    scope.gen.burst(3); scope.gen.fire_burst()           # burst(None) = infinite; burst_off()
```

Every argument is validated before anything is sent (UART/SPI data must fit the width, video lines the standard, I²C addresses are 7-bit, CAN/LIN take up to 4 data bytes and I²C up to 8). Omitted arguments keep the scope's current value. Everything here is restored by `preserved()` and the pytest fixture.

### Deep capture and analysis

`capture(points=N)` reads a longer record from the scope's deep memory. Plain `capture()` stays at 4 000 points; if the front panel left a deeper setting, it is used only for that read and put back. The depth is always restored when `capture()` returns, fails, or is interrupted with Ctrl-C (one exception: a second Ctrl-C, see Troubleshooting below).

| points per channel | channels | sample rate at 500 µs/div | record | transfer |
| --- | --- | --- | --- | --- |
| 4 000 (default) | 1 or 2 | 0.5 MSa/s | 8 ms | < 0.5 s |
| 40 000 | 1 / 2 | 5 MSa/s | 8 ms | 1.3 s / 2.7 s |
| 400 000 | 1 / 2 | 50 MSa/s | 8 ms | 15 s / 30 s |
| 4 000 000 | 1 / 2 | 250 / 125 MSa/s (cap) | 16 / 32 ms | 2.5 min / 5 min |
| 8 000 000 | 1 only | 250 MSa/s (cap) | 32 ms | 5 min |

Sample rate = `points / (16 × timebase)`, capped at 250 MSa/s (one channel) or 125 MSa/s (two); past the cap the record gets longer instead. The USB link runs at about 26 kB/s, so budget about 40 s per million samples per channel.

```python
cap = scope.capture(points=400_000, progress=lambda done, total: print(f"{100 * done // total}%"))
tr = cap.ch1

# find rare events (times are seconds from the trigger, which is the middle sample)
for ev in tr.find.pulses(width_lt=400e-6, polarity="either"):     # glitches
    print(ev.time, ev.width)
tr.find.gaps(longer_than=2e-3)                 # dropouts, stuck lines
tr.find.runts(low=1.0, high=4.0)               # pulses that cross 1 V but not 4 V
tr.find.outside(lo=-0.5, hi=5.5)               # overshoot, spikes
tr.find.period_outliers(tol=0.02)              # cycles more than 2 % off the median period
zoom = tr.window(ev, before=50e-6, after=50e-6)   # a sub-trace around an event, same time reference

# statistics and spectrum
tr.stats.periods()          # Stats(count, mean, std, min, max, pk_pk): std = RMS period jitter
tr.stats.widths("positive"), tr.stats.duty(), tr.stats.histogram()
sp = tr.spectrum(window="flattop", unit="dBV")    # windows rect hann hamming blackman flattop; dBV Vrms V
sp.peaks(5), sp.thd(harmonics=5)                  # THD in %, harmonics 2..6 of the strongest peak

# board check: fails on any event, and on no signal or a threshold the signal never crosses
scope.check_no_events(1, "pulses", width_lt=400e-6, points=400_000, captures=5)
```

The same functions work on any numpy array: `metrideck.analysis.pulses(volts, srate, ...)`, `cycles`, `describe`, `histogram`, `spectrum`. An edge needs the signal to span at least 3 ADC counts; otherwise (or with a level outside the signal) the finders raise `UnusableSignal`, a `ValueError`, never "no events". `Capture.to_csv` refuses more than 1 000 000 rows unless `force=True`; `save()` writes a compressed `.npz`. Plots of long records are drawn as min/max pairs. The CSV's time column is relative to the trigger (the middle sample), like the plot and the report.

**Measurement items (scope):**
`vmax vmin vpp vtop vbase vamp vavg vmid overshoot preshoot period freq rise fall duty nduty pwidth nwidth`.

**Computed items (`computed=True`):**
`vmax vmin vpp vavg vrms period freq duty rise`. VRMS is only available computed, because the scope's own VRMS returns a placeholder on this firmware.

**Errors** (all derive from `DsoError`):

| error | meaning |
| --- | --- |
| `ScopeNotFound` | no scope on USB |
| `ScopeTimeout` | the scope didn't answer |
| `ProtocolError` | the scope sent something malformed |
| `NoTrigger` | no waveform arrived (Normal sweep, no signal) |
| `InvalidMeasurement` | the scope couldn't measure (no signal) |
| `SettingMismatch` | strict mode: the scope kept another value |
| `CheckFailed` | out of limits, or no signal (`value is None`) |

**Data you can trust.** These cases are refused rather than returned as plausible numbers:
- **Clipped signals.** A signal beyond the ADC range at the current V/div makes voltage items (`vmax`, `vpp`, …) fail with `"signal clipped"`. Time items (`freq`, `duty`) still work.
- **Stale frames.** Every capture's metadata is checked against the scope's settings. A stale frame is retried once and then rejected.
- **Stopped scope.** A check on a stopped scope is an error. `capture()` on a stopped scope returns its frozen frame with `capture.fresh == False`. A single shot keeps that frame: it is not fresh, but it still belongs to the current settings and can be measured — until a settings change makes it predate them, which the check then refuses. Frozen-frame timestamps record when the frame was downloaded, and voltage conversion uses the offsets read from the scope at download. Saved NPZ files preserve freshness. Loading a legacy NPZ without freshness data gives `capture.fresh is None`.

**Settings the scope adjusts.** The scope silently clamps or rounds some values. The library reads every setting back, retries writes the scope ignored, and logs a warning when the scope kept a different value. `Scope.open(strict=True)` raises instead. Illegal values (a timebase that isn't a 1-2-5 step, an unknown generator shape, an out-of-range amplitude) are rejected with `ValueError` before anything is sent.

---

## Command-line reference

Every command accepts `--json` (before the subcommand, e.g. `metrideck --json info`). `--fake` uses the simulator. Exit codes: **0** ok/pass, **1** check failed (including no signal or a clipped signal), **2** error (scope not found, USB, timeout, bad arguments, scope stopped), **130** interrupted with Ctrl-C (except `watch`, which exits 0).

| command | what it does |
| --- | --- |
| `metrideck info` | identity + all settings |
| `metrideck get ch1` (`ch2`, `timebase`, `trigger`, `gen`, `acquire`) | show one group |
| `metrideck set ch1 scale=2 offset=0 coupling=dc` | change settings (values accept `500u`, `1k`, `2M`) |
| `metrideck set ch1 bwlimit=on invert=off` | bandwidth limit and invert |
| `metrideck set timebase scale=500u` | timebase scale |
| `metrideck set trigger source=ch1 level=2.5 slope=rise sweep=auto` | edge trigger |
| `metrideck set trigger holdoff=10u` | trigger holdoff |
| `metrideck trigger pulse when=greater width=400u level=2.5` | trigger modes: `edge pulse slope timeout interval runt video pattern uart lin can i2c spi`; bus data as `data=0x12,0x34` |
| `metrideck trigger force` | force one acquisition |
| `metrideck acquire type=average count=16` | acquisition type (`normal`/`average`/`peak`) and averages |
| `metrideck gen sine 1k 2 [--offset 0] [--duty 25] [--on/--off]` | generator; `metrideck gen off` switches it off |
| `metrideck arb 1 wave.csv` | upload one period (-1..1, `.csv`/`.txt`/`.npy`) into ARB slot 1–4, then `metrideck gen arb1 1k 2` |
| `metrideck mod am freq=200 depth=100` / `metrideck mod fm ...` / `metrideck mod off` | generator modulation |
| `metrideck burst 3` / `metrideck burst infinite` / `metrideck burst fire` / `metrideck burst off` | generator burst |
| `metrideck measure ch1 freq vpp duty [--computed] [--enable]` | measurements |
| `metrideck capture --csv f.csv --npz f.npz --plot f.png` | capture enabled channels |
| `metrideck capture --points 400k --npz rec.npz` | deep capture (`4k 40k 400k 4M 8M`; progress on stderr) |
| `metrideck find ch1 pulses width_lt=400u polarity=either [--points 400k] [--captures 10]` | event search: exit 0 none, 1 found; kinds `pulses gaps runts outside period_outliers` |
| `metrideck spectrum ch1 [--window flattop] [--unit dBV] [--peaks 5] [--csv spec.csv]` | strongest peaks and THD |
| `metrideck stats ch1 [periods\|widths\|duty\|histogram]` | cycle statistics (jitter) or a histogram |
| `... --from rec.npz` | run `find`, `spectrum`, or `stats` on a saved capture without the scope |
| `metrideck check ch1 freq 990..1010 [--computed] [--enable]` | pass/fail |
| `metrideck watch ch1 freq vpp --every 0.5` | live readout (Ctrl-C to stop) |
| `metrideck log --read hantek:ch1.freq --read fluke123:A.main --every 8 --duration 30m` | log readings from one or more instruments into the log folder (see [Logging readings](#logging-readings)) |
| `metrideck raw ":TIMebase:SCALe?"` | send any SCPI command (see firmware hazards below) |

`--enable` turns a channel on for that one command and then restores it. `set` and `gen` leave their changes in place; `measure`, `capture` and `check` don't change the scope.

---

## Fluke 123 ScopeMeter

MetriDeck can also drive a **Fluke 123** over its optical serial cable: status and readings, waveform captures, TrendPlot download, screenshots, setups, front-panel actions and the clock. Tested on one meter with firmware `V02.04`. On the real meter so far: readings, captures, TrendPlot download, screenshot, sending a setup back (`PS`), the default setup and reset, setting the clock, and a transfer cut off part-way (2026-11-30, see [F5a](docs/hardware-notes.md#f5a-verified-on-the-bench-on-2026-11-30)). Setup-register queries (`QS n`) have run on the real meter (all ten registers were empty); writing and recalling registers (`SS`, `RS`), the other front-panel actions and switching the meter off and on have only run against the simulator. See [what is not yet verified](docs/hardware-notes.md#f6-not-yet-verified-on-the-real-meter). MetriDeck also supports the Fluke 199C over the same optical serial cable. Its model id, reading names (`R1`, `R2`) and TrendPlot channels differ from the 123 examples below (see [its section](docs/hardware-notes.md#fluke-199c-scopemeter)); the Fluke 190 Series II runs only as a simulator (see [A simulated Fluke 190](#a-simulated-fluke-190)). Other ScopeMeter models are not supported.

**Install** the `fluke` extra (pyserial):

```powershell
python -m pip install "metrideck[fluke]"                 # [gui,fluke] with the desktop app
# or from the release wheel:
python -m pip install "metrideck-0.2.0-py3-none-any.whl[fluke]"
```

**Connect** the meter's optical serial cable to the PC and note its COM port (Device Manager → **Ports (COM & LPT)**). There is no baud rate to set: MetriDeck finds the meter at 1200 or 19200 baud, transfers at 19200 and leaves it at 1200. Wire inputs A and B to your circuit as usual. The CLI, `Fluke123.connect()` and the `pytest` plugin share the meter through the scope service (see [Several instruments](#several-instruments)).

**Command line:** add the meter once, then use the `fluke` commands. Replace `COM6` with your port.

```powershell
metrideck instruments add fluke123 COM6   # once

metrideck fluke id                        # identity, firmware, interface version
metrideck fluke status                    # status and error words
metrideck fluke readings                  # main and sub readings (plus statistics in TrendPlot)
metrideck fluke readings A.main B.main
metrideck --json fluke readings           # --json goes before `fluke`

metrideck fluke capture AB --csv ab.csv --npz ab.npz     # present traces
metrideck fluke capture A --minmax --csv minmax.csv      # min/max record (TrendPlot off)

metrideck fluke trend download A --csv trend-a.csv       # the meter's TrendPlot (TrendPlot on)
metrideck fluke trend download --log AB                  # the same recording as a log (see Logging readings)
metrideck fluke trend stats

metrideck fluke screen meter.png          # screenshot, about 20 s

metrideck fluke setup show                # also --raw, and --register 1..10
metrideck fluke setup save bench          # writes bench.fluke-setup.json
metrideck fluke setup load bench.fluke-setup.json
metrideck fluke setup store 1             # the meter's own registers
metrideck fluke setup recall 1

metrideck fluke clock                     # --sync sets it from the PC
metrideck fluke auto                      # also: arm, trigger, default, reset
metrideck fluke keypad lock               # or unlock
metrideck fluke power off                 # `power on`: only on the power adapter, needs --direct; both untested on a real meter
metrideck fluke clear-memory --yes        # erases all of the meter's memories
```

**Changing settings:** a meter whose settings MetriDeck can change grows a settings form on its panel, and the same writes are on the command line. Today that is the Fluke 123 and the Fluke 199C, each with a table of values verified on the real meter. Each meter gates its writes its own way: the 199C refuses every write while AUTO is on. The desktop app gets past that by itself (below); the command line's `fluke set` refuses while AUTO is on, so AUTO must be off on the meter there. The 123's trigger level is set by the meter while AUTO is on, so changing it needs MANUAL on the meter. `fluke199c` below is the instrument ID the meter was added with (`metrideck instruments add fluke199c COM6`); `-i` picks it, because the `fluke` group drives a 123 by default.

```powershell
metrideck -i fluke199c fluke settings                  # the settings this meter's table lets you change
metrideck -i fluke199c fluke settings --choices        # their verified values
metrideck -i fluke199c fluke set "A range" "2 V/div" "Trigger source" B
```

Every change saves the meter's present setup to a backup under `captures\setup-backups\<instrument id>` (the newest 50 per meter are kept) before the write goes out, then reads the meter back and checks every edited node. Only values checked on the real meter are offered or accepted.

Try it without a meter with `metrideck fluke --fake readings`. The simulated meter is in scope mode; set `METRIDECK_FLUKE_FAKE_MODE=trend` for TrendPlot.

**Python:**

```python
from metrideck.instruments.fluke import Fluke123

with Fluke123.connect("fluke123") as meter:       # through the scope service; fake=True = simulator
    print(meter.identity, meter.readings())
    capture, settings = meter.capture("AB")       # A is channel 1, B is channel 2
    capture.save("fluke.npz")
    if meter.trend_active():
        record = meter.trend("A")                 # record.minimum, record.maximum, record.step_s
```

Worth knowing:

- A trace with any overloaded or invalid sample is refused: check the meter's range. Gaps in a TrendPlot (unfilled or off-scale steps) are NaN in Python and empty cells in the CSV.
- TrendPlot times come from the meter's clock, which may never have been set; set it with `metrideck fluke clock --sync`.
- `setup load` sends a saved setup back byte for byte, and only if the file is unchanged and comes from the same model and firmware. Fluke's manual warns that a wrong or altered setup block can crash the meter.
- In the desktop app each configured meter has its own workbench under the **Meters** tab (see [Several instruments](#several-instruments)): status, readings, settings and clock, **Capture A / B / A+B** on the capture bar above the plot, into the Library, with a **Min/Max (deep)** checkbox, **Auto set**, **Arm**, **Force trigger**, **Screenshot…**, **Sync clock**, **Lock/Unlock keypad**, **Save setup…** and **Load setup…** buttons, and a **Meter** menu (default setup, stored setups, Power off, Reset, Clear memories). Everything goes through the scope service, so the window shares the meter instead of fighting over the COM port. **Power on** is greyed out on purpose: a meter that is off cannot be reached through the service — wake it with its own power button, or `metrideck fluke --direct power on`.

The meter's observed behaviour is written up in [docs/hardware-notes.md](docs/hardware-notes.md#fluke-123-scopemeter).

---

## Board tests with pytest

Installing `metrideck` registers a `pytest` plugin providing the `scope` fixture. The fixture restores every setting a test changes. When a test fails, its last capture (or a fresh one) is saved to `metrideck-artifacts/<test>.npz` (plus `.png` when `[plot]` is installed). See [examples/test_example_board.py](examples/test_example_board.py).

```python
def test_clock(scope):
    scope.ch1.set(scale=2)
    scope.timebase.scale = 500e-6
    scope.check(1, "freq", 990, 1010)
    scope.check(1, "vpp", 4.5, 5.5)
```

```powershell
python -m pytest path/to/test_board.py -v              # real scope
python -m pytest path/to/test_board.py -v --metrideck-fake   # simulator
```

Options: `--metrideck-fake`, `--metrideck-resource <visa string>`, `--metrideck-artifacts DIR`, `--metrideck-direct`, `--metrideck-wait-scope S`.

For tests that use a Fluke 123, the plugin also provides [`instrument()`](#meters-in-pytest).

**Speed:** on the real unit each query takes about 0.15 s, and every check makes a fresh acquisition (about 1.5 s) before measuring (about 0.9 s per scope measurement). Putting related checks in one test, and computing several items from one `capture()`, is much faster than many tiny tests.

---

## Sharing the scope

The scope has one USB connection, so by default `Scope.open()`, `metrideck`, the MetriDeck desktop app, and the `pytest` plugin go through the **scope service** (`metrideck service`), a background process that owns USB and lets programs take turns. The first program starts it automatically, and it exits 10 minutes after the last client disconnects. While running with `[gui]` installed it shows a dark-themed tray icon (green = free, amber = in use, red = last USB attempt failed). Without PySide6, or with `--no-tray`, it runs headless.

```python
s = Scope.open()                             # waits for the scope if another program has it
Scope.open(wait_s=30)                        # give up (ScopeBusy) after 30 s; default: wait forever
Scope.open(direct=True)                      # bypass the service; refused while it has clients
Scope.open(share=True)                       # take the scope per operation, not for the whole session
```

- **Lock rules:** a normal client holds the scope from `Scope.open()` until it closes; other programs queue FIFO. A `share=True` client holds it only during one call or a `with scope.transport.hold():` block. MetriDeck is served after waiting programs, and can pre-empt a holder (`Preempted` on the holder's next call).
- **Be polite:** `scope.on_release_request(fn)` calls `fn(requester)` on a background thread when another program asks you to let go.
- **Command line:** `metrideck --direct ...`, `metrideck --wait-scope S ...`.
- **Service commands:** `metrideck service --status` (JSON state), `metrideck service --stop [--force]`, `metrideck service --fake --no-tray` (a simulated scope and one simulated meter, `fluke123`, whatever the instrument list says — and a simulated Fluke 190 too, if `METRIDECK_FAKE_FLUKE190` is set: see [A simulated Fluke 190](#a-simulated-fluke-190)).
- **Service log:** Windows `%LOCALAPPDATA%\MetriDeck\service\service.log`, Linux `~/.local/share/MetriDeck/service/service.log` (override directory with `METRIDECK_SERVICE_DIR`).

---

## Several instruments

The scope service also shares Fluke 123 meters (they need the `fluke` extra, see [Fluke 123 ScopeMeter](#fluke-123-scopemeter)). Each instrument has its own lock, so one program can use the scope while another uses a meter. The scope is always there as `hantek`; add each meter once, with the COM port of its cable.

```powershell
metrideck instruments add fluke123 COM6   # named fluke123, then fluke123-2, ...; or --id NAME
metrideck instruments scan                # look for meters on other COM ports; --add adds them
metrideck instruments list                # also: metrideck instruments remove ID
metrideck status                          # who is using each instrument (starts no service)

metrideck -i fluke123 capture --npz a.npz --csv a.csv    # inputs A and B (A alone if B is off)
metrideck -i fluke123 measure a main sub                 # main sub max avg min max_time avg_time min_time
metrideck -i fluke123 watch a main --every 1
```

- **`-i NAME`** (before the command) picks the instrument; the default is `hantek`. A Fluke takes `capture`, `measure`, `watch` and `fluke`. Other commands, and the options `--points`, `--wait`, `--computed` and `--enable`, are refused on it.
- **`scan`** sends the Fluke identity query (`ID`) to each COM port that is neither configured nor in use by the service, so other devices on those ports receive it too. It adds nothing without `--add`.
- **The instrument list** is Windows `%APPDATA%\MetriDeck\instruments.json`, Linux `~/.config/MetriDeck/instruments.json` (`METRIDECK_INSTRUMENTS` names another file). `add` and `remove` tell a running service to read it again.
- **Lock rules** are the scope's: a program holds a meter from connecting until it closes, others queue, and `--wait-scope S` gives up. The service closes a meter's port, leaving the meter at 1200 baud, once nobody has held or waited for it for 30 s.

### A simulated Fluke 190

The Fluke 190 Series II is in no instrument list: the registry refuses to hold it (its model is not `addable`), because its numbers are still to be confirmed on the bench. Before the bench there is one simulated slot on a simulated service, and `METRIDECK_FAKE_FLUKE190` says which shape that slot is. Set it for the **service**, not for the client: the client finds the meter in what that service reports.

```powershell
$env:METRIDECK_FAKE_FLUKE190 = 4               # 1 or 4: the four-input Series II; 2: the two-channel one
metrideck service --fake --no-tray             # adds `fluke190` on port FAKE190 beside `fluke123` on FAKE
metrideck status                               # hantek, fluke123, fluke190 - who is using each
metrideck -i fluke190 fluke readings           # its four display slots: R1..R4
metrideck -i fluke190 fluke capture AB --csv ab.csv
```

- **`1` or `4`** is the four-input Series II (slot and model `fluke190`), **`2`** the two-channel one (`fluke190-2ch`, whose inputs are A and B), and **unset or empty** no Fluke 190 at all. Any other value is an error the service refuses to start with.
- The slot's id and model are those names and its port is `FAKE190`, so `metrideck status` lists it beside the simulated scope and 123; `-i fluke190` finds it through the running service rather than in `%APPDATA%\MetriDeck\instruments.json`, and `metrideck instruments add fluke190 COM6` is refused by design.
- A Series II answers no `CV`; MetriDeck does not offer `clear-memory` for it (the meter has `CM`, but its memories are not MetriDeck's to erase); and it leaves its display held after `setup recall` (`fluke arm` runs it again); its setup registers are 1 to 15. `metrideck fluke --fake` is the simulated **123**: to try a 190, start the fake service as above and leave `--fake` out.

### In the desktop app

Bench instruments are split across two dedicated top-level tabs: **Waveforms** holds bench oscilloscopes (`Hantek`), the bench-wide **All instruments** view, and **+ Add instrument…**; **Meters** holds configured Fluke ScopeMeters and `OpenLCR` meters beneath a configurable live watch deck (presets, adjustable columns, custom tiles, rolling sparklines, **Live All**, and **Hide Tiles** / **Show Tiles**). Selecting a tile or meter pill switches the workbench below; a Hantek measurement tile opens a read-only Hantek view there (every scalar measurement of CH1 and CH2 in a Meter view, or the live frame in a Waveform view), with **Open in Waveforms** for the scope's own capture and settings controls. While the **Meters** tab is shown, it polls the scope for its Hantek tiles; if a poll fails (no trigger in Normal sweep, say), the deck's notice and the status bar say so, named as the Hantek's, and the tiles keep the last good frame's values. The next good frame clears the notice, and so does leaving the tab or pausing **Live All**. A Fluke 199C tile names the reading it wants, not a display: its menu (and **+ Add tile**) lists every reading on input A and B (V rms, V AC, V AC PWM, V peak-to-peak, Hz), marks the ones the meter shows now, and picking one the meter isn't showing sets the meter up, with R1 or R2 chosen for it. The 199C refuses an edited setup while AUTO is on, so the desktop app leaves AUTO first, as found on the bench: it recalls setup register 15, which must hold a setup stored with AUTO off (once: press MANUAL on the meter, then **Meter** menu → **Store setup** → **15**), and then writes the setup AUTO had chosen with AUTO off and your change. The meter is left in MANUAL with AUTO's ranges; press AUTO on it to autorange again. The app can't check register 15 first (the 199C answers a request for it with its live setup), so it recalls it and looks at what the meter has after. If register 15 is empty, the meter refuses the recall, nothing changes, and the tile goes back to the reading its display shows. If register 15 was stored with AUTO on, the meter is left with register 15's setup, still in AUTO; the change isn't sent, and the app names the backup of the setup it had. On the bench meter, a reading change made while AUTO was on worked this way (R1 to A · Hz): only the reading and AUTO changed, and the meter kept the ranges AUTO had chosen. Each write saves a backup first, and if the meter falls into full AUTO (how it takes a setup it finds invalid) the app says so and names the backup. The 199C shows two readings at once, so tiles asking for a third turn amber under a notice that says so, and the meter is left as it is until a tile is removed or switched to a reading already shown.

![The Meters tab with the configurable live watch deck and Fluke 123 panel (demo mode)](docs/images/metrideck-demo-instruments.png)

- **Meter pages** show the meter's identity, status, readings, settings and clock. The header shows **Read from the meter at** HH:MM:SS beside **Refresh**, and one **Sync clock** button sits beside the clock line, amber when the clock is more than 60 s off. The capture bar above the plot holds a blue **Capture A+B** button (**Capture A+B+C+D** on a four-input Fluke 190), the per-input buttons, **Min/Max (deep)** where the meter has it, **Download recording**, and the **Name** and **Notes** fields. The name counts up after each saved capture (`Fluke 123 1`, `Fluke 123 2`), and a status line under the bar says **Capturing…**, **Saving capture…**, **Working…** or the failure. Inputs switched off on the meter are disabled, and **Scope view** uses the meter's V/div and zero-marker positions when in volts mode. A Fluke 190's and 199C's display slots (R1, R2 and, on the 190, R3 and R4) name their source and unit (a row `R1 · A` reading `1.234 V`); the 123 shows bare numbers in its A and B columns. A missing value shows –. A meter whose settings are not decoded (the Fluke 190) says so instead of showing an empty table. **Auto set**, **Arm**, **Force trigger**, **Screenshot…**, **Lock/Unlock keypad**, **Save setup…** and **Load setup…** are buttons on the page; the **Meter** menu has default setup, its stored setups, Power off, Reset and, on the 123 only, Clear memories. **Power on** is greyed out: a meter that is off can't be reached through the service.
- **All instruments** is a bench view: one lane per instrument, with its status dot, its key settings and its latest capture. **Capture all** captures them in parallel (for a meter, whichever of its inputs are switched on; a four-input Fluke 190, whose settings MetriDeck cannot decode, has all four, A to D, captured); an instrument another program is using is waited for for 5 s and then skipped, with the reason shown on its lane. Each run writes a note beside the captures (`captures\groups\<id>.json`) naming every file it captured or skipped, and its captures share one group.

![The All instruments bench view after a Capture all (demo mode)](docs/images/metrideck-demo-capture-all.png)

- **+ Add instrument…** opens a dialog that **Scan**s the free COM ports for meters, **Add**s one to the instrument list and **Remove**s configured ones, telling a running service to read the list again.

![The Add instrument dialog](docs/images/metrideck-demo-add-instrument.png)

- Meter captures keep their own identity and units in the Library: the **Group** column links captures from one Capture all run, Analyse and Report label the meter's channels A and B and carry their units, and Report's **Add whole group** ticks every capture of a group at once. The screenshots above come from demo mode; re-shoot them with `python tools/desk_screenshots.py`.

### The `fluke` commands

`metrideck fluke ...` goes through the service too.

- **Which meter:** the one named by `-i`, else the only configured one. With several, choose with `-i` or `--port`.
- **`--port`** (or `METRIDECK_FLUKE_PORT`): a configured meter's port selects that meter, still through the service. A port that no configured meter is on is opened directly, so commands that only give a port keep working without `instruments add`. `-i` overrides the variable; a `--port` on the command line that disagrees with `-i` is an error.
- **`--direct`** opens the serial port in this program: `metrideck fluke --direct --port COM6 id` (with `-i`, `--port` can be left out). It is refused while the service has that port open.
- **`fluke power on` needs `--direct`** (`metrideck fluke --direct --port COM6 power on`), because the service can't reach a meter that is off.

### Meters in Python

```python
from metrideck.instruments.fluke import Fluke123

with Fluke123.connect("fluke123") as meter:             # through the service; held until closed
    print(meter.readings())

Fluke123.connect("fluke123", share=True)                # held per command, or in `with meter.hold():`
Fluke123.connect(direct=True, port="COM6")              # opens the port here, not through the service
Fluke123.connect(fake=True)                             # this program's own simulated meter, no service
```

### Meters in pytest

The `instrument(id)` fixture gives a test any instrument. `instrument("hantek")` is the `scope` fixture, and the scope is opened only when it is asked for, so a run that uses only meters leaves the scope free.

```python
def test_both(instrument):
    meter = instrument("fluke123")
    assert meter.readings(["A.main"])["A.main"] is not None
    instrument("hantek").check(1, "freq", 990, 1010)
```

A meter is connected when first asked for and held until the run ends. Unlike the scope's, **a meter's settings are not restored** after a test. As with the scope, if another client takes a meter over, the run stops as interrupted. `--metrideck-wait-scope S` applies to meters too, `--metrideck-fake` gives a simulated meter without the service, and `--metrideck-direct` affects only the scope.

---

## Logging readings

`metrideck log` records readings into a CSV, one row at a time, from one or more instruments at once, until it runs out of time or rows or you press Ctrl-C. Which instruments it opens is decided by the `--read` arguments, not by `-i`. Each instrument is held for the length of one row and given straight back, so MetriDeck, another CLI or a script keeps its turns with it; an instrument that cannot be reached leaves its own cells empty and says why, and the row is written anyway. A log always goes through the scope service, so `--direct` is refused for it.

```powershell
metrideck log --read hantek:ch1.freq --read fluke123:A.main --every 8 --duration 30m
metrideck log --read fluke123:A.main --every 0.5 --rows 500 --name "Bench warm-up"
metrideck log --read hantek:ch1.freq --read hantek:ch2.vpp --every 2 --waveform-every 60
metrideck log --read fluke123:A.main --every 5 --save-preset bench.json   # writes the definition, opens nothing
metrideck log --preset bench.json --duration 2h        # start a saved definition again
metrideck --json log --read fluke123:A.main --every 5 --rows 20    # one JSON line per row, on stdout
```

| option | what it does |
| --- | --- |
| `--read INSTR:READING` | one reading to log (`hantek:ch1.freq`, `fluke123:A.main`); repeat it for more. The Hantek's readings are its measurement items; a Fluke 123's are its main/sub readings and statistics |
| `--every S` | seconds between rows (default 1, or the preset's). It is a **requested** cadence: see the measured costs below |
| `--duration 2h\|90m\|30s` | stop after this long; a row never starts after the deadline |
| `--rows N` | stop after N rows (with `--duration`, whichever comes first) |
| `--waveform-every N` | also capture a waveform every N rows, into the Library, filed under the log. One instrument supplies it: the **first instrument the log's readings name**, so a scope-plus-meter log captures the scope unless its meter reading is listed first. If that instrument cannot be had, that row's waveform is skipped and the journal says so |
| `--trigger EXPR` | cross-instrument correlation rule (repeatable), e.g. `fluke123:A.main>5.0:both:hantek` or `openlcr:primary<90e-6:bookmark`; bookmarks rows in `.events.jsonl` and/or triggers synchronized scope captures into the log's Library group |
| `--parquet` | also write an Apache Parquet file alongside the CSV with embedded sidecar metadata (requires `pip install "metrideck[parquet]"`) |
| `--name NAME` | the log's name, used in its file names (default `log`) |
| `--out DIR` | where the log goes. Default: the log folder in the desk settings (`Documents\MetriDeck\logs` unless you changed it) |
| `--preset FILE` / `--save-preset FILE` | start from / write a saved definition; the options above override a preset |

The definition — readings, cadence, stop conditions — is checked before any instrument is opened, so a reading an instrument does not have, or an interval under 0.2 s, is refused while nothing on the bench has been touched.

**When an instrument goes missing.** An instrument that is busy, unplugged or not answering costs only its own cells: they stay empty, the reason goes in the journal, and the log keeps its cadence and its other instruments. The scope service is a different case. A log works through one connection to the service and does not pick that connection back up: if the service stops — an idle stop, a restart, or a crash — the log writes the row it was on, ends with `failed: lost connection to <instrument>` as its reason (the desktop says the same word, and `metrideck log` exits with 2), and closes its three files. Start a new log once the service is back; the files of the one that ended are complete as far as they go.

**One log is three files** in the log folder, all named `<YYYY-mm-dd_HHMMSS>_<name>` (then `_2`, `_3`, … if that name is taken):

- **`…csv`** — `time` (ISO 8601 with the PC's UTC offset) and `elapsed_s`, then one column per reading, named `<instrument>.<reading>` plus its unit when the instrument states one (`hantek.ch1.freq [Hz]`; a Fluke reading other than a time has no unit to state). A missing value is an empty cell. A row is written whole or not at all.
- **`…json`** — the sidecar: the definition, each instrument's identity, model and settings at the start, when it started and stopped and why, how many rows it wrote, counts of the errors, settings changes, delays and waveforms, the last events of each kind, and the journal's name. Rewritten atomically about once a second and at the end.
- **`…events.jsonl`** — the journal: every error, settings change, delay and waveform as one JSON line, the complete history on disk.

The **Library** tab lists logs (time, name, rows, instruments, why it stopped) under its captures; double-click one to open its folder. It only lists what is in the log folder it was given (the desk setting's `logs_dir`, `Documents\MetriDeck\logs` by default), which is what no `--out` at all gives you; a log written with `--out` somewhere else is on disk but not in that list.

**In the desktop app**, the **Log** tab does the same: tick readings from the instruments the service knows, set **Every**, the **Stop** condition (manual, a duration, a number of rows, or either) and **Waveforms** every N rows, then **Start** / **Stop**. **Save preset…** and **Load preset…** are the same files the CLI's `--preset` uses. **Load preset…** refuses a preset it cannot show - a cadence, duration or row count outside what its fields hold, one more precise than its fields can enter, or a reading whose instrument is not connected - and names every one of them instead of quietly shortening the log; nothing is changed until a preset that fits is chosen. The CLI takes a wider range than the tab's fields do (any duration, any interval from 0.2 s), so a preset that the tab refuses still runs with `metrideck log --preset`. The tab shows the latest row and the notices, and keeps up however slow the rest of the window is — the log itself runs in its own worker, and the full history is in the files. Closing the window while a log runs asks first and waits for the row in flight.

**A meter's TrendPlot** can be exported the same way, without logging anything live:

```powershell
metrideck fluke trend download --log AB          # both inputs as one log, in the log folder
metrideck fluke trend download --log AB --out D:\logs
metrideck fluke memory list                      # inspect occupied stored setup/memory registers
metrideck fluke memory recall 15 --npz mem15.npz # recall register 15 and capture its trace
```

### OpenLCR (`FNIRSI LC1020E`) CLI

```powershell
metrideck --fake lcr measure                     # single reading (or real meter via service)
metrideck --fake lcr sweep --freqs 100,1000,10000 --csv sweep.csv --xlsx sweep.xlsx
metrideck --fake lcr batch --nominal 1e-4 --unit F --tol-pct 10 --count 3 --manual --csv batch.csv
metrideck --fake lcr screen --out screen.bmp     # 320x240 RGB565 BMP screen dump
metrideck --fake lcr set --freq 10K --level 0.6  # change settings; each one is read back
```

`lcr set` and `lcr sweep` hold the meter for the whole command, so another program cannot change it halfway. `lcr set` reads each setting back: a meter that takes something else (a frequency it rounds to one of its own, say) is reported as a `warning:` line, or in a `"warnings"` list with `--json`. A sweep puts the meter's settings back when it ends, bias last; when it fails, its own error is the one reported, and any setting that could not be put back is named with it.

That writes the same three files: one row per sample time, each input's min and max with its unit, and a sidecar that says the step and first sample time of each grid. The times are put on this computer's clock when the meter's clock agrees with ours to within a minute; they stay the meter's own when it does not, and also when this computer's own reading falls in the hour its clock change repeats - a wall time that happened twice is not one instant, and an hour is not something to guess. The sidecar always says which it used (`time_source`), why (`time_reason`, blank when the two clocks agreed) and how far apart the clocks were (`meter_minus_pc_s`), so the arithmetic can be redone; the `elapsed_s` column is the spacing that holds whichever clock you believe. A statistic's date on a record that spans several days is inferred from the clock read - the sidecar keeps the raw seconds since midnight and says whether the record itself confirms that date (`date_verified`). Set the meter's clock first with `metrideck fluke clock --sync`.

Like every other log, this one reaches the meter through the MetriDeck service: `--direct` is refused for `--log`, as is a port no meter in the instrument list is on (`trend download A --csv` still opens `--port` itself, as it always did). The meter is held for the download alone and given back before the files are written, so another program keeps its turn while a day of TrendPlot is being written out. Its columns and its sidecar name the meter the recording came from - `fluke123-2` for the second one on the bench - so a log can still be traced back to its meter.

**What one read costs, measured on the bench (2026-12-03, through the service, 10 reads each, each inside its own `hold()`, scope at 5 ms/div with both channels on, 4K frame).** These are single reads, not whole rows: a logged row also takes the instrument's settings snapshot — a `QS` block for the Fluke — so a row costs more than these numbers say.

| read | min | median | max |
| --- | --- | --- | --- |
| `hantek:ch1.freq` | 3.71 s | 4.32 s | 4.80 s |
| `fluke123:A.main` | 0.31 s | 0.33 s | 0.36 s |

A Hantek measurement is that slow because `measure` works on a live acquisition. If the measurement panel was off it turns `:MEASure:ENABle` on, which brings the panel onto the scope's screen, and switches it off again afterwards (a panel that was already on is left on). Then it takes a fresh frame: on a **running** scope that means run-cycling it and reading a 4K frame back, which is also how clipping is spotted; a stopped scope hands over its frozen frame instead, without the run-cycle. Only then come the item queries, one `:MEASure:CHANnel<n>:ITEM?` per item, about 0.7–0.9 s each. Slower timebases cost more, and a log of a Hantek reading repeats all of this for every row.

So start from an interval of at least 1.5 × the row time you measured: roughly **7.5 s** for a Hantek frequency at 5 ms/div, and roughly **every 0.5 s** for a Fluke-only log. Both are starting estimates, not limits — time your own row and set the interval from it; at 0.5 s a meter row can still run late, because the `QS` snapshot is part of it. Asking for faster rows is not an error: the runner never starts two rows less than half an interval apart, so the rows simply come late, and each row that starts more than **half an interval** after it was due is written once to the journal as a `delay` and counted in the sidecar. See [hardware notes](docs/hardware-notes.md) for what the scope does while a log runs.

---

## Troubleshooting, uninstall and driver rollback

### Common failure recovery

- **Scope not found / Windows Code 43:** plug the scope's rear USB port directly into the PC (not through a USB 2.0 hub) and verify **WinUSB** is installed for **DSO2D15** in Zadig.
- **Scope service unavailable:** run `metrideck service --status`, check Windows `%LOCALAPPDATA%\MetriDeck\service\service.log` (Linux `~/.local/share/MetriDeck/service/service.log`), or press **Capture** again in MetriDeck to restart the service.
- **Scope busy:** check who holds it with `metrideck service --status` or in the MetriDeck status bar. Use **Ask to release** first, or **Override** / `metrideck service --stop --force` only if you want to interrupt the running script or test.
- **Missed trigger (`NoTrigger`):** switch Trigger Sweep from `normal` to `auto`, or verify the trigger source and level match the input signal.
- **Interrupted deep capture twice (double Ctrl-C):** Ctrl-C once during a deep read waits for the transfer to finish so the scope stays healthy. Interrupting twice leaves the deep depth set (`memory depth left at ...`); the service or next capture finishes draining the old transfer before restoring depth. Until then, do not change depth or Run/Stop by hand. If the scope ends up returning `NoTrigger` on every capture, run one capture at the interrupted memory depth (for example `metrideck capture --points 400k --npz recover.npz`) to resume and finish the old transfer. Reopening USB is not a reliable cure.
- **Filing a bug report:** use **Help → Copy diagnostics** in MetriDeck (it omits serial numbers, local paths, and service tokens) and attach it to the [GitHub issue template](https://github.com/AlligatorDan/MetriDeck/issues).

### Uninstall

1. Stop any running scope service:

   ```powershell
   metrideck service --stop --force
   ```

2. Uninstall the Python package:

   ```powershell
   python -m pip uninstall metrideck
   ```

3. Optionally remove local settings, logs, demo data, and saved libraries:
   - `%APPDATA%\MetriDeck` / Linux `~/.config/MetriDeck` (MetriDeck settings and instrument registry)
   - `%LOCALAPPDATA%\MetriDeck` / Linux `~/.local/share/MetriDeck` (scope service logs and endpoint state)
   - `%LOCALAPPDATA%\MetriDeck Demo` / Linux `~/.local/share/MetriDeck Demo` (demo mode data)
   - `Documents\MetriDeck` (your saved captures, logs, and exported reports — back up first if needed)

### Roll back the WinUSB driver (restore Hantek stock USB driver)

Zadig replaces the Windows driver for **DSO2D15** with **WinUSB**, which Hantek's official PC software does not use. To revert:

1. Connect and power on the **DSO2D15**.
2. Open **Device Manager** (`devmgmt.msc`).
3. Expand **Universal Serial Bus devices**, right-click **DSO2D15**, and choose **Uninstall device**.
4. Tick **Attempt to remove the driver for this device** (if shown) and confirm **Uninstall**.
5. Unplug the USB cable and plug it back in (or install Hantek's stock DSO2000 driver package if you want Hantek's desktop utility again).

---

## Known limitations and firmware quirks

- **Tested hardware only:** verified on a Hantek DSO2D15 running firmware `3.0.0(230831.00)`. Other DSO2000 models or firmware versions may differ.
- **Unsupported firmware features:** `WINdow` trigger, `HRESolution` acquisition type, and LIN trigger level do not work on firmware `3.0.0` and are omitted. Horizontal position moves only the scope screen, not captured data. Whether averaging reaches captured data is not yet verified (`capture()` restarts acquisition, which may reset the average).
- **Not covered:** math/FFT, cursors, mask, and display settings (results never leave the scope over USB), ROLL/XY timebase modes, and protocol decode.
- **Commands that hang USB until the scope is power-cycled:** sending an arbitrary-waveform upload that is not exactly 4096 points, writing a `:SETUp:ALL?` reply back with `:SETUp:ALL`, `*RST`, or `:CALibrate:*`. Avoid these with `metrideck raw`; `upload_arb()` / `metrideck arb` always send exactly 4096 valid points.
- **Firmware workarounds built into the library** (details and evidence in [docs/hardware-notes.md](docs/hardware-notes.md)):
  - Waveform readout uses the undocumented `PRIVate:WAVeform:DATA:ALL?` (documented `:WAVeform:DATA:ALL?` sends CH1 twice when both channels are enabled).
  - Run/stop uses the undocumented `:RUNning ON|OFF` (Single sweep stops the scope, and switching back to Auto does not restart it).
  - `capture()` and `measure()` stop and restart acquisition so a setting change does not return a stale frame.
  - Unmeasurable items return `1.000e+03` (indistinguishable from 1 kHz); only verified items are offered, and a time measurement reading `0` means no signal.
  - `:ACQuire:SRATe?` is stale; sample rate comes from each capture's header metadata.
  - Silent dropped writes are handled via read-back and retry.

---

## More about MetriDeck

- [Strategic Roadmap](docs/metrideck-strategic-roadmap.md) defines MetriDeck's multi-instrument architecture, hardware archetypes, and phased roadmap.
- [ADR 001: Meter Workspace Boundary](docs/adr/001-meter-workspace.md) documents the Waveforms + Meters UI architecture boundary.
- [Release notes](docs/release-notes.md) list what Phase 2 adds and fixes, what was verified on the bench, and what is still open.
- [Hardware quirks](docs/hardware-notes.md) documents firmware behavior, waveform metadata, and deep-transfer recovery, and what the Fluke 123 and 199C were observed to do.
- [Lessons learned](docs/lessons-learned.md) covers reliable captures and automated bench tests.
- [Planned features](docs/planned-features.md) outlines ideas for future releases.

## Contributing

For editable development installs, running the unit/simulator/hardware test suites, and building release wheels, see [CONTRIBUTING.md](CONTRIBUTING.md).
