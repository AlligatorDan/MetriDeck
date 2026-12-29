# Logging, Pluggable Storage & External Capture Importers

## 1. Multi-instrument logging (`metrideck log`)

`metrideck log` records synchronized rows into a CSV from one or more instruments (scopes, Fluke ScopeMeters, SCPI DMMs, OpenLCR, power supplies, electronic loads and [I/O boards](bench-io.md)) until it reaches a duration/row limit or you press Ctrl-C.

- Instruments are chosen by `--read` (not `-i`), and each instrument is held only for one row so MetriDeck, another CLI, or a script keeps sharing the bench.
- Logs always run through the background service (`--direct` is refused). Definitions (readings, cadence `>= 0.2 s`, stop conditions) are validated before touching hardware.

```powershell
metrideck log --read hantek:ch1.freq --read fluke123:A.main --every 8 --duration 30m
metrideck log --read fluke123:A.main --every 0.5 --rows 500 --name "Bench warm-up"
metrideck log --read hantek:ch1.freq --read hantek:ch2.vpp --every 2 --waveform-every 60
metrideck log --read fluke123:A.main --every 5 --save-preset bench.json
metrideck log --preset bench.json --duration 2h
metrideck log --read fixture:t_board --read spd3303x:CH1.current --every 1 --trigger "fixture:lid is open:bookmark"
metrideck --json log --read fluke123:A.main --every 5 --rows 20    # JSONL rows on stdout
```

| Option | What it does |
| --- | --- |
| `--read INSTR:READING` | Reading to log (`hantek:ch1.freq`, `fluke123:A.main`, `openlcr:primary`, `my-dmm:primary`, `spd3303x:CH1.current` of a supply, `sdl1020x:power` of a load, `fixture:t_board` of an I/O board); repeat for more |
| `--every S` | Requested seconds between rows (default `1`, min `0.2`) |
| `--duration 2h\|90m\|30s` | Stop after this long; no new row starts after the deadline |
| `--rows N` | Stop after `N` rows (with `--duration`, whichever comes first) |
| `--waveform-every N` | Also capture a waveform every N rows, into the Library, filed under the log. One instrument supplies it: the **first instrument in the log's readings that has waveforms**, so a scope-plus-meter log captures the scope unless its ScopeMeter reading is listed first. LCR meters, supplies, loads and I/O boards are passed over. If that instrument cannot be had, that row's waveform is skipped and the journal says so |
| `--trigger EXPR` | Cross-instrument correlation rule (repeatable), e.g. `fluke123:A.main>5.0:both:hantek` or `openlcr:primary<90e-6:bookmark`; for a named value of an I/O board `fixture:lid is open:bookmark`; bookmarks rows in `.events.jsonl` and/or triggers synchronized scope captures into the log's Library group |
| `--parquet` | Also write an Apache Parquet file alongside the CSV with embedded sidecar metadata (`pip install "metrideck[parquet]"`) |
| `--name NAME` | Log name used in file stems (default `log`) |
| `--out DIR` | Output directory (defaults to desk `logs_dir`, usually `Documents\MetriDeck\logs`) |
| `--preset FILE` / `--save-preset FILE` | Load or save a reusable log definition (CLI options override preset values) |

### I/O boards in a log

Every output and input of a board is a reading, under its name in the description file. A log takes no control: it records what the service knows, also while a script switches the outputs, and asks the board for nothing more.

- **How old a value can be:** the service asks the board every `poll_s` (1 s unless its file says otherwise). A log with shorter intervals repeats values; for faster ones set a smaller `poll_s`.
- **Named values are numbers in the CSV,** and the head of the column says what they mean: `fixture.lid [closed=0 open=1]`. The Log tab and the text output of the command show the names.
- **Triggers with `is`:** `fixture:lid is open:bookmark` fires in the row in which the value appears, not again while it stays. `>`, `<` and `outside` fire in every row in which they hold, as with other readings.
- **An empty cell** has its reason in the journal: `fault: open` for a probe that is not connected, or that there is no contact with the board.
- **An output that cannot report itself** (`readback: none`) is recorded as it was told last. The `.json` file says so.

### Output files (3 files per log)

Named `<YYYY-mm-dd_HHMMSS>_<name>` (with `_2`, `_3`, … on clash):

- **`*.csv`** — `time` (ISO 8601 with local UTC offset), `elapsed_s`, and one column per reading (`<instrument>.<reading> [unit]`). Empty cell on missing/failed read; rows are committed atomically.
- **`*.json`** — Sidecar metadata: definition, instrument identities/settings at start, timestamps, stop reason, row count, event counts, recent event tails, and journal filename (rewritten atomically ~once/second and on stop).
- **`*.events.jsonl`** — Complete append-only event journal (errors, settings changes, delays, waveforms, correlation bookmarks).

**Missing instruments vs. stopped service:** An unreachable or busy instrument leaves only its own cells empty and logs the reason in the journal. If the background service itself stops mid-run, the log finishes the current row, records `failed: lost connection to <instrument>`, closes cleanly, and exits `2`.

**TrendPlot download as a log:**

```powershell
metrideck fluke trend download --log AB
metrideck fluke trend download --log AB --out D:\logs
```

Writes the same 3-file log structure (min/max columns per input). Timestamps are aligned to PC time when the meter clock agrees within 1 minute (and outside ambiguous DST fallback hours); otherwise the meter's clock is kept and `time_source`, `time_reason`, and `meter_minus_pc_s` are recorded in the sidecar. Sync first with `metrideck fluke clock --sync`.

### Bench read-cost estimates (measured 2026-12-03, 5 ms/div, 2 ch, 4K frame)

| Single read (through service) | Min | Median | Max |
| --- | --- | --- | --- |
| `hantek:ch1.freq` | 3.71 s | 4.32 s | 4.80 s |
| `fluke123:A.main` | 0.31 s | 0.33 s | 0.36 s |

Start with an interval of at least `1.5×` your measured row time (roughly **7.5 s** for Hantek readings, **0.5 s** for Fluke-only logs). Rows that start more than half an interval late are logged as `delay` events in the journal.

---

## 2. Pluggable large-capture storage (`NPZ` / `Parquet` / `HDF5`)

MetriDeck's `CaptureStore` (`metrideck.save_capture_data` / `metrideck.load_capture_data`) supports three storage backends across the Library, CLI (`--out`, `--format`, `--from`), Python API, and Desk **Open capture…**:

| Format | Extensions | Optional extra | Notes |
| --- | --- | --- | --- |
| **NPZ** (`npz`) | `.npz` | Built-in | Default for captures `<= 1 000 000` points/channel; zero extra dependencies |
| **Parquet** (`parquet`) | `.parquet`, `.pq` | `pip install "metrideck[parquet]"` | ZSTD compression, 250k-row groups, fast row-group slice-on-read |
| **HDF5** (`hdf5`) | `.h5`, `.hdf5` | `pip install "metrideck[hdf5]"` | Chunked gzip `/traces/ch{n}/volts` datasets + attributes, supports unequal channel lengths and slice-on-read |

- **`--format auto` (default):** Uses `.npz` for `<= 1M` points per channel, automatically switches to Parquet (or HDF5 if channels have unequal lengths / `pyarrow` is absent) above `1M` points, and falls back gracefully to `.npz` with a notice if optional backends are not installed. An explicit `.parquet`/`.h5` suffix on `--out` is always honored.
- **Pre-flight validation:** `metrideck capture --out ... --format ...` validates backend availability and output path collisions *before* opening hardware.
- **Memory-safe Excel reports:** For captures exceeding **500,000 points** (`DEEP_CSV_LIMIT`), **Report** omits raw per-channel CSV dumps and links the full-resolution `.npz`/`.parquet`/`.h5` file beside the workbook.

```powershell
metrideck --fake capture --out deep --format parquet
metrideck stats ch1 periods --from deep.parquet
```

---

## 3. External capture importers

Import captures from third-party oscilloscopes into the MetriDeck **Library** (ready for **Analyse**, cursors, math channels, and **Report**) via CLI (`metrideck import`), Python API (`metrideck.import_capture`), or Desk (**Library → Import…** / **File → Import capture…**, `Ctrl+I`):

| Format ID | File types | Supported dialects |
| --- | --- | --- |
| `csv` | `.csv`, `.txt` | **Rigol** (`X,CH1,CH2,Start,Increment`), **Siglent** (`Second,Volt` + header block), **Tektronix** (5-column inline & preamble), **European** (`;`-delimited decimal-comma), and **generic / MetriDeck** CSV |
| `rigol-wfm` | `.bin` | **Rigol `RG01` / `RG03` `.bin`** (`DHO800/900/1000/4000`, `MSO5000`) |
| `tek-wfm` | `.wfm` | **Tektronix `:WFM#003`** (077-0220-xx; little/big-endian int & float payloads, label channel detection, precharge/postcharge offsets) |
| `siglent-bin` | `.bin`, `.trc` | **Siglent raw `WAVEDESC`** (`.bin` / `.trc`; preserves channel `wave_source`, probe attenuation, offset, and sparsing) |
| `lecroy-trc` | `.trc` | **Teledyne LeCroy `.trc`** (template `LECROY_2_3`, one sweep per file; a sequence of several segments is refused) |

> **CSV files that are refused:** a capture has one fixed sample rate, so a file whose time column is clearly uneven, or has an unknown unit in brackets, is an error. A single missing or repeated row can go unnoticed when the times are printed with few digits (`0, 1, 2, 4, 5`): the sample rate is then slightly wrong. A blank or non-numeric sample stays in its place as a gap. Units in the headings (`mV`, `A`, `ms`) are used.

> **What an import could not keep** is said in notes: a channel number that is there twice, a unit that is not known (the values stay as they are, with that unit), digital channels, or further frames. They are printed by `metrideck import`, shown by the Library, and kept with the capture as `Import notes`.

> **Siglent trigger position:** Siglent's two programming guides disagree on the sign of the trigger delay. MetriDeck follows the newer one, which names the SDS800X HD. It has not been checked on a scope: compare the trigger position of a delayed capture with the scope's screen.

> **Explicitly deferred binary formats:** Rigol `DS1000Z` `.wfm` (`01 FF FF FF`), legacy Tektronix `:WFM#001`/`:WFM#002`, and Siglent USB `.bin` v1.0 / v2.0 / v4.0 containers are **explicitly rejected** with an actionable `ImportFormatError` (CLI exit code `2`) rather than guessed, pending hardware-exported reference fixtures. Export those scopes as CSV (or Rigol `RG01` `.bin` / raw `WAVEDESC`) instead.

```powershell
metrideck import tek_rail.wfm --name "3V3 Rail" --storage parquet
metrideck import dho804.bin --notes "switching ripple"
```
