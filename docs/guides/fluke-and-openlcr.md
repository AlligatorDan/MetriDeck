# Fluke ScopeMeters & OpenLCR Guide

MetriDeck drives **Fluke ScopeMeters** (`123`, `199C`, `190-202` Series II — plus protocol-compatible siblings `124/125` and `192C/196C/215C/225C`) and the **FNIRSI LC1020E (OpenLCR)** impedance bridge through the shared background service (`InstrumentSlot`), CLI, Python API, `pytest`, and Desk **Meters** / **Waveforms** tabs.

Install the serial extra (`pyserial`):

```powershell
python -m pip install "metrideck[fluke]"       # or "metrideck[gui,fluke]" with Desk UI
```

---

## Fluke ScopeMeters (120, 190C & 190 Series II)

### Connecting & registering

1. Connect the optical serial cable (123 / 199C) or USB VCP cable (190-202) and note its COM port (Device Manager → **Ports (COM & LPT)**).
2. Add the meter once (no baud rate setup needed — MetriDeck probes 1200 / 19200 baud on optical cables automatically):

```powershell
metrideck instruments add fluke123 COM6        # or fluke199c / fluke190-2ch
metrideck instruments scan --add               # auto-discover Fluke meters on free COM ports
```

> **Hardware verification notes:**
> - **Fluke 123 (`V02.04`):** Readings, captures, TrendPlot download, screenshots, `PS` setup load, default/reset, clock sync, and interrupted-transfer recovery are bench-verified (see [`docs/hardware-notes.md`](../hardware-notes.md#fluke-123-scopemeter)). Storing/recalling registers (`SS`/`RS`) and `power off`/`on` have only run on the simulator.
> - **Fluke 199C (`V08.04`):** Bench-verified optical serial, `R1`/`R2` readings, TrendPlot + recording guard, register 15 AUTO exit, capture depth up to 3,000 16-bit samples per input (glitch detect off; the count depends on the timebase), and `RP` replay of past screens (see [`docs/hardware-notes.md`](../hardware-notes.md#fluke-199c-scopemeter)).
> - **Fluke 190-202 (`fluke190-2ch`, `V11.46`):** Full bench-verified USB VCP control — 2-channel waveforms (300 glitch-detect, 3k/10k 16-bit normal/smooth, 30k ScopeRecord), 4 reading slots (`R1`–`R4`), dedicated 4 mm DMM input (11 functions), 23 writable setup controls with direct AUTO exit, 100-frame `RP` replay, cursors, TrendPlot + recording guard, and full-color `FBRLE2D` screenshots (see [`docs/hardware-notes.md`](../hardware-notes.md#fluke-190-202-scopemeter-190-series-ii-2-channels)).
> - **Fluke 124 / 125**, **192C / 196C / 215C / 225C**, and **4-channel Fluke 190 Series II (`fluke190`)** are explicitly marked **protocol-compatible / untested**.

### Command line (`metrideck fluke ...`)

```powershell
metrideck fluke id                        # identity, firmware, interface version
metrideck fluke status                    # status and error words
metrideck fluke readings                  # main and sub readings (plus TrendPlot stats)
metrideck fluke readings A.main B.main
metrideck --json fluke readings           # --json goes before `fluke`

metrideck fluke capture AB --csv ab.csv --npz ab.npz
metrideck fluke capture A --minmax --csv minmax.csv      # min/max record (TrendPlot off)
metrideck -i fluke190-2ch fluke samples full             # 190-202 depth: fast (300) | normal | full | smooth
metrideck -i fluke199c fluke samples normal              # 199C depth: fast (300) | normal | smooth (AUTO off)
metrideck -i fluke199c fluke replay -f -3                # 199C / 190-202: show a past screen (then capture it)

metrideck fluke trend download A --csv trend-a.csv       # meter's TrendPlot (TrendPlot on)
metrideck fluke trend download --log AB                  # export as a MetriDeck 3-file log
metrideck fluke trend stats

metrideck fluke memory list                              # inspect occupied memory registers
metrideck fluke memory recall 15 --npz mem15.npz         # recall register 15 & capture live

metrideck fluke screen meter.png                         # monochrome (123/199C) or color FBRLE2D (190-202)

metrideck fluke setup show                               # also --raw, --register 1..10 (1..15 on 190 and 199C)
metrideck fluke setup save bench                         # writes bench.fluke-setup.json
metrideck fluke setup load bench.fluke-setup.json        # strict model + firmware match required
metrideck fluke setup store 1                            # store/recall meter registers
metrideck fluke setup recall 1

metrideck fluke clock                                    # --sync sets meter clock from PC
metrideck fluke auto                                     # also: arm, trigger, default, reset
metrideck fluke keypad lock                              # or unlock
metrideck fluke power off                                # `power on` needs --direct on power adapter
metrideck fluke clear-memory --yes                       # 123 only (disabled on 190 Series II)
```

Try without hardware using `metrideck fluke --fake readings` (set `METRIDECK_FLUKE_FAKE_MODE=trend` for TrendPlot mode).

- **Selecting a meter:** `-i NAME` selects a configured meter (otherwise the only configured one). `--port COM6` (or `METRIDECK_FLUKE_PORT`) routes through the service if that port is configured, or opens directly if unconfigured. `--direct` bypasses the service (required for `fluke power on`).
- **Generic multi-instrument shortcuts:** `metrideck -i fluke123 capture`, `measure a main sub`, and `watch a main --every 1` work through `-i`.

### Changing settings & AUTO-mode handling

**Changing settings:** a meter whose settings MetriDeck can change grows a settings form on its panel, and the same writes are on the command line. Today that covers the **Fluke 123 and the Fluke 199C** as well as the **Fluke 190-202 (`fluke190-2ch`)**, each with a table of values verified on the real meter. Each meter gates its writes its own way: the 199C refuses every write while AUTO is on, whereas the 190-202 exits AUTO directly; the command line's `fluke set` refuses on a 199C while AUTO is on, so AUTO must be off on the meter there. The 123's trigger level is set by the meter while AUTO is on, so changing it needs MANUAL on the meter.

```powershell
metrideck -i fluke199c fluke settings                  # writable settings for this meter
metrideck -i fluke199c fluke settings --choices        # bench-verified allowed values
metrideck -i fluke199c fluke set "A range" "2 V/div" "Trigger source" B
```

Every write automatically saves a backup of the meter's current setup under `captures\setup-backups\<instrument-id>` (keeping the newest 50 per meter) before sending anything, then reads back and verifies every changed field.

**Fluke 199C AUTO bypass in the desktop app:**
1. Once on the meter: press **MANUAL**, then **Meter → Store setup → 15** (stores a MANUAL setup in register 15).
2. When you pick a new tile reading or change a setting while AUTO is on, MetriDeck recalls register 15 to exit AUTO, then writes AUTO's chosen ranges with AUTO off plus your edit — leaving the meter in MANUAL with AUTO's ranges (press **AUTO** on the meter to autorange again).
3. Because a 199C answers a `QS 15` query with its live setup, MetriDeck cannot inspect register 15 beforehand: if register 15 is empty, the recall is refused cleanly and nothing changes; if register 15 was stored with AUTO on, the edit is aborted and the backup path is shown.
4. A 199C displays at most two readings (`R1`/`R2`): a tile requesting a third distinct reading turns amber until another tile is removed or changed.

In Python, `set_settings(changes, backup_dir, auto_off_register=15)` does the same. The command line refuses a change while AUTO is on: turn it off on the meter first. If a meter falls back into full AUTO because it did not accept a setup, MetriDeck says so and names the backup.

### Worth knowing

- Overloaded/invalid trace samples are refused rather than silently plotted; check the meter's range. TrendPlot gaps appear as `NaN` in Python and blank cells in CSV.
- `setup load` sends a saved setup back byte-for-byte only if unchanged and matching the exact model and firmware.
- **Recall & capture** in the Desk panel asks confirmation first, backs up the current setup, recalls the register, and captures only enabled inputs live under the recalled setup.
- **Depth** (199C and 190-202): the panel's Depth box sets the meter's acquisition mode. On a 199C, **Glitch detect** gives 300 min/max pairs per input, and **Normal** or **Smooth** give up to 3,000 16-bit samples per input: 3,000 from 100 ns to 5 µs/div, 2,400 at 10 µs/div and slower, 1,200 at 200 ns/div. Picking it while AUTO is on uses the register 15 bypass above, and AUTO on the meter switches glitch detect back on (the box follows on the next Refresh).
- **Partial sweeps** (199C, 190-202): from about 100 ms/div the meter sends only the part of the sweep it has drawn so far. MetriDeck keeps that capture and labels it (settings `Fluke partial sweep`, for example `813 of 2400 samples (406.5 ms of 1.2 s)`). If inputs A and B come back with different lengths, a held display (Freeze or HOLD) is cut to the shorter one; a running display is refused, because A and B then came from different sweeps. Capture one input, or freeze the meter and capture again.
- **Replay** (199C and 190-202): the Replay row picks a past screen of the meter's replay buffer (`-1` is the screen before the newest; the row shows how many it holds after a Refresh). **Capture frame** shows that screen on the meter, captures the inputs that are on, and records `Fluke replay frame` and `Fluke replay screens` with it; the meter stays in Replay until **Back to live**. On a 199C a past screen is always 300 min/max pairs, whatever the Depth. Back to live empties the meter's buffer, which refills about a screen per sweep (up to 100): press **Refresh** before reaching for an older screen.

### Simulated 4-channel Fluke 190 (`METRIDECK_FAKE_FLUKE190`)

The 4-channel Fluke 190 Series II (`fluke190`) is not addable to `instruments.json` until verified on 4-channel hardware. To exercise it against the simulated service:

```powershell
$env:METRIDECK_FAKE_FLUKE190 = 4               # 1 or 4: 4-ch fluke190; 2: 2-ch fluke190-2ch
metrideck service --fake --no-tray             # exposes `fluke190` on FAKE190 beside hantek & fluke123
metrideck status
metrideck -i fluke190 fluke readings           # display slots R1..R4
metrideck -i fluke190 fluke capture AB --csv ab.csv
```

### Fluke in Python

```python
from metrideck.instruments.fluke import Fluke123

with Fluke123.connect("fluke123") as meter:             # through service; fake=True = simulator
    print(meter.identity, meter.readings())
    capture, settings = meter.capture("AB")             # A -> CH1, B -> CH2
    capture.save("fluke.npz")
    if meter.trend_active():
        record = meter.trend("A")                       # record.minimum, record.maximum, record.step_s

# Additional connection modes:
Fluke123.connect("fluke123", share=True)                # per-command lock or `with meter.hold():`
Fluke123.connect(direct=True, port="COM6")              # bypass service
```

---

## OpenLCR (`FNIRSI LC1020E`)

Bench-verified on `OpenLCR v1.0.0` and `v1.1.2` (`115200 8N1 DTR=True`, USB-CDC serial). Add it via **+ Add instrument…** or `metrideck instruments add openlcr COM7`.

```powershell
metrideck --fake lcr info
metrideck --fake lcr measure
metrideck --fake lcr watch --interval 1
metrideck --fake lcr set --freq 10K --level 0.6
metrideck --fake lcr sweep --freqs 100,1000,10000 --csv sweep.csv --xlsx reports   # a folder
metrideck --fake lcr batch --nominal 100 --unit uF --tol-pct 10 --count 3 --manual --csv batch.csv
metrideck --fake lcr screen screen.bmp                  # 320x240 RGB565 BMP
```

- `lcr set` reads every setting back and warns if the meter rounded or rejected a value (e.g. unsupported frequency).
- `lcr batch` takes `--nominal`, `--tol-low` and `--tol-high` in `--unit` (`uF`, `nF`, `kOhm`, `mH`, …). A part passes only on a reading that the meter calls stable. The exit code is 1 if any part did not pass, also one that was open. A batch that does not finish (timeout, lost connection, Ctrl+C) still shows and saves the parts that were measured, and ends with the exit code of what stopped it. `--sec-max` and `--sec-min` need `--sec-param`, which names the quantity that the limit is for.
- `lcr sweep` holds the meter for the full sweep and restores all settings (bias last) when finished or on error.
- The component batch in the desktop has the same units in a list beside **Nominal**: `pF`, `nF`, `µF`, `F`, `µH`, `mH`, `H`, `Ohm`, `kOhm` and `MOhm`. A nominal value of 0 is refused.
- In the Desk **Meters** tab, OpenLCR provides live readouts, automated 100 Hz–100 kHz log-frequency sweeps, **Record Part** / **Auto-Stab** PASS/FAIL component batching, **Save to Library** (the **Library** lists them under **LCR sweeps and batches**), and Excel **Report** export. While **Auto-Stab** runs, the nominal value, unit, tolerance and **Sec Max** are locked: stop it to change them.
