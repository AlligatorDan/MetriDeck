# Phase 3A: Multi-Vendor SCPI Drivers, Large-Capture Storage & Importers — Design Spec

Date: 2026-12-16. Target release: `v0.3.0`. Baseline: `v0.2.1` (`c8e3360`).
Reference: [MetriDeck Strategic Roadmap](../../metrideck-strategic-roadmap.md) (Phase 3A: P3.1, P3.2, P3.3) & [Desk Design System](../../design-system.md).

---

## 1. Intent

MetriDeck `v0.2.1` proves the headless-first architecture (`CLI` + `Python API` + `pytest` + `Service` + `Desk`) across three hardware archetypes (Hantek USB oscilloscope, Fluke 120/190C/190-202 optical-serial ScopeMeters, and OpenLCR). However, each driver is currently hardwired into `instruments/models.py`, `instruments/registry.py`, `service/server.py`, and the Desk UI, and captures only persist to `.npz` files written by MetriDeck itself.

Phase 3A removes those bottlenecks in three clean, incremental workstreams:

1. **P3.1 — Hybrid Plugin & Declarative YAML SCPI Driver Layer:** Formal capability protocols, `metrideck.drivers` entry-point loading, generalized multi-transport registry (`serial`, `tcp`, `visa`), and a declarative YAML SCPI profile engine with firmware quirk hooks (validating Archetype 4: Bench DMMs & Programmable DC Supplies/Loads).
2. **P3.2 — Zero-Driver LAN/TCP Oscilloscopes:** Pure-Python TCP/LXI SCPI scope drivers for **Siglent HD** (`SDS802X/804X HD`, `SDS1000X/3000X HD`) and **Rigol DHO** (`DHO802/804`, `DHO900`), optional NI-VISA USBTMC fallback, and a shared `ScpiScopePanel` plugged into the Scope-First **Waveforms** tab.
3. **P3.3 — Large-Capture Storage & External Importers:** Optional Parquet/HDF5 waveform storage for 8M–50M point captures, plus pure-Python importers for Rigol, Siglent, and Tektronix `.csv`, `.wfm`, and `.bin` files directly into **Library → Analyse → Report**.

---

## 2. Architectural Invariants & Non-Goals

### Mandatory Invariants
- **Headless-First Parity:** Zero `PySide6` imports in `drivers/`, `transport.py`, `storage/`, `importers/`, or `service/`. Every feature works identically via CLI (`metrideck`), Python API, `pytest`, and deterministic `--fake` simulators.
- **Zero Regression for Existing Bench Hardware:** Hantek DSO2D15, Fluke 123/199C/190-202, OpenLCR, existing `instruments.json` (`format: 1`), and all `.npz` + `.json` library captures remain 100% backward compatible.
- **Explicit Tested vs. Protocol-Compatible Labeling:** Every new SCPI driver/profile defaults to `tested_firmware = None` (*Protocol-compatible / simulator-verified*) until verified on physical hardware with exact firmware version recorded.
- **Safe-State Contract Ready for Phase 4:** Every `PowerStimulus` and `ElectronicLoad` driver implements explicit `safe_state()` and `preserved()` context-manager rollback (turning outputs off / restoring setpoints on exit or error).
- **Sanitized Diagnostics:** New TCP hostnames/IPs, VISA resource strings, and serial numbers follow the existing diagnostics redaction rules.

### Non-Goals (Deferred)
- No MCU/Pi Auxiliary Bench I/O (`MBP v1`) or Modbus RTU/TCP — that is **Phase 3B (`v0.3.5`)**.
- No automated YAML test-plan sequencer (`*.metrideck.yaml`), live Run tab, or golden-waveform mask checking — that is **Phase 4 (`v0.4.0`)**.
- No serial bus decoders or `.sr`/`.vcd` export — that is **Phase 5 (`v0.5.0`)**.
- No mDNS/Zeroconf background network flooding on startup; LAN scopes use explicit IP/host entry plus optional on-demand LXI/VXI-11 probe in **Add instrument…**.

---

## 3. Workstream P3.1 — Driver Layer, Transports & YAML SCPI Profiles

### 3.1 Generalized Transports (`src/metrideck/transport.py`)
Keep the existing `Transport` protocol (`timeout_ms`, `write`, `write_raw`, `read_raw`, `query`, `close`) and add:

| Transport | Connection Scheme | Purpose |
| --- | --- | --- |
| `TcpSocketTransport` | `tcp://<host>:<port>` (e.g. `tcp://192.168.1.50:5025`) | Pure-Python `socket` SCPI (zero drivers on Windows/Linux). Supports line reads (`\n`) and IEEE-488.2 definite-length binary blocks (`#<n><digits><payload>`), clean `SO_KEEPALIVE`, and deterministic timeout/EOF handling. |
| `SerialScpiTransport` | `COMx` / `/dev/tty*` (with optional `baud`, `eol`, `dtr`) | Text/binary SCPI over USB-CDC / RS-232 serial (e.g. OWON XDM1041, OWON SPE6103). Persistent port handle with configurable `pacing_ms`. |
| `VisaTransport` | `USB0::...::INSTR` / `TCPIP0::...::INSTR` | Extend `open(..., backend="auto" | "py" | "ni")`. Default `"py"` preserves current Hantek behavior; `"auto"` tries NI-VISA (`""`) for non-Hantek USBTMC instruments before falling back to `"@py"`, avoiding forced Zadig WinUSB replacement. |
| `FakeScpiTransport` | In-memory (`--fake`) | Deterministic scripted SCPI responder supporting command pacing assertions, quirk reproduction, and binary waveform generation. |

### 3.2 Registry & Model Extension (`instruments/models.py`, `instruments/registry.py`)
- Extend `ModelDescription.connection` from `Literal["usb", "serial"]` to `Literal["usb", "serial", "tcp", "visa"]` (plus `capabilities: frozenset[str]` naming supported capability protocols).
- Extend `InstrumentConfig` backward-compatibly:
  ```python
  @dataclass(frozen=True)
  class InstrumentConfig:
      id: str
      model: str
      port: str | None = None          # serial port (COM6, /dev/ttyACM0) — preserved for format: 1
      address: str | None = None       # tcp://host:port or VISA resource string
      options: dict[str, Any] = field(default_factory=dict)  # baud, timeout_ms, backend, etc.
  ```
  - Existing `instruments.json` entries with `{"id", "model", "port"}` load identically.
  - Validation checks `port` for `serial` models, `address` (strict `tcp://<host>:<port>` or valid VISA resource) for `tcp`/`visa` models, and prevents duplicate `(port or address)` conflicts across configured slots.
  - `InstrumentConfig.endpoint` helper returns `port or address or "usb"`.

### 3.3 Capability Protocols (`src/metrideck/drivers/protocols.py`)
Six `@runtime_checkable` `Protocol` classes (zero Qt dependencies):

1. **`WaveformSource`**: `channels`, `capture(channels=..., points=...) -> Capture`, `settings() -> dict[str, str]`, `set_settings(changes: dict[str, str]) -> dict[str, str]`, optional `live_frame()`.
2. **`ScalarMeter`**: `reading_fields: tuple[str, ...]`, `read_measurements() -> dict[str, Measurement]`, optional `set_function(fn: str)` (where `Measurement(value: float | None, unit: str, mode: str, overload: bool = False)`).
3. **`LcrSweeper`**: `measure()`, `sweep(frequencies, ...)`, `set_settings(...)` (existing OpenLCR driver conforms directly).
4. **`SignalGenerator`**: `set_output(on: bool)`, `configure(...)`, `safe_state()`.
5. **`PowerStimulus`**: `channels: tuple[str, ...]`, `set_voltage(ch, volts)`, `set_current(ch, amps)`, `set_output(ch, on: bool)`, `read_output(ch) -> PowerReading`, `safe_state()` (all outputs OFF), `preserved()`.
6. **`ElectronicLoad`**: `set_mode(mode)`, `set_level(value)`, `set_input(on: bool)`, `read_input() -> LoadReading`, `safe_state()` (input OFF), `preserved()`.

### 3.4 Plugin Discovery (`src/metrideck/drivers/loader.py`)
- Built-in drivers (Hantek, Fluke, OpenLCR, Siglent HD, Rigol DHO) and bundled YAML profiles register into a central `DriverRegistry`.
- Third-party packages register via `[project.entry-points."metrideck.drivers"]`, returning a `DriverRegistration(model: ModelDescription, open_link: Callable, open_driver: Callable, fake_factory: Callable | None, panel_factory: Callable | None)`.
- User-supplied custom YAML profiles load from `platformdirs.user_config_path("MetriDeck") / "profiles/*.yaml"` (strictly validated on load; malformed files log a warning and are skipped without crashing startup).
- `service/slots.py` (`InstrumentSlot`) accepts any `Link` conforming to `open()`, `close()`, `identity`, and `lost` — removing the hardcoded `if config.model == "openlcr"` dispatch in `service/server.py` and replacing it with `registry.open_link(config)`.
- Protocol 2 service adds generic SCPI forwarding ops (`scpi_write`, `scpi_query`, `scpi_query_binary`) gated by the existing per-slot `Broker` lock & `io` mutex.

### 3.5 Declarative YAML SCPI Profile Schema (`src/metrideck/drivers/scpi_profile.py`)
Dependency: add `PyYAML` to core dependencies (also required by Phase 4 `*.metrideck.yaml` workflows).

Example profile (`src/metrideck/drivers/profiles/siglent_spd3303x.yaml`):
```yaml
format: 1
id: siglent-spd3303x
display_name: Siglent SPD3303X-E
archetype: power_stimulus          # scalar_meter | power_stimulus | electronic_load
connection: tcp                    # tcp | serial | visa
default_port: 5025
idn_match: "(?i)Siglent.*SPD3303"
tested_firmware: null              # null -> labelled "Protocol-compatible (untested)"
pacing_ms: 50                      # global minimum gap between commands
channels: ["CH1", "CH2"]

commands:
  set_voltage:
    write: "{ch}:VOLTage {value:.4f}"
    query: "{ch}:VOLTage?"
    settle_ms: 100
  set_current:
    write: "{ch}:CURRent {value:.4f}"
    query: "{ch}:CURRent?"
    settle_ms: 100
  set_output:
    write: "OUTPut {ch},{on_off}"
    settle_ms: 300                 # Siglent SPD firmware quirk: ~300 ms relay/SCPI settle
  read_voltage:
    query: "MEASure:VOLTage? {ch}"
    unit: "V"
  read_current:
    query: "MEASure:CURRent? {ch}"
    unit: "A"

safe_state:
  outputs: off
```

Quirk hook support built into `ScpiProfileDriver`:
- **`pacing_ms` (profile) & `settle_ms` (per-command):** Enforced monotonically inside the driver under the slot's I/O lock (verifiable with deterministic fake clocks in tests).
- **`regex` & `scale` / `offset` / `overload_pattern`:** Handles firmware response quirks cleanly in data (e.g., OWON XDM1041 `FREQ` scaling transform `scale: 0.001` or `1000.0` depending on quirk spec, `9.9E37` / `OL` mapped to `Measurement(value=None, overload=True)`).
- **`readback_verify`:** Optional post-write query verifying the instrument accepted the requested setpoint.
- **Bundled Phase 3A profiles (all with deterministic `--fake` simulators):**
  1. `owon-xdm1041` (`scalar_meter`, `serial`, includes `FREQ` scaling quirk hook + test)
  2. `siglent-sdm3045x` (`scalar_meter`, `tcp`, sibling-compatible with `SDM3055`/`SDM3065X`)
  3. `siglent-spd3303x` (`power_stimulus`, `tcp`, includes `300 ms` `OUTPut` settle quirk + test; sibling `siglent-spd1305x`)
  4. `owon-spe6103` (`power_stimulus`, `serial`)
  5. `siglent-sdl1020x` (`electronic_load`, `tcp`)

### 3.6 CLI, Python API & Desk Surface for P3.1
- **CLI:**
  - `metrideck instruments add --model siglent-sdm3045x --address tcp://192.168.1.50:5025 --id dmm1`
  - `metrideck meter read <id>` / `metrideck meter watch <id>` (unified across any `ScalarMeter`)
  - `metrideck psu set <id> --ch CH1 --voltage 5.0 --current 1.0 --on` / `metrideck psu off <id>` / `metrideck psu status <id>`
  - `metrideck log` automatically discovers readings from every `ScalarMeter` and `PowerStimulus` slot via `sources.py`.
- **Python API:** `metrideck.open_instrument(id_or_config)` returning the typed capability driver, plus `with psu.preserved(): ...` safe-state context manager.
- **Desk (`Meters` tab):**
  - Watch deck tiles (`MeterWatchDeck`) automatically offer every `ScalarMeter` / `PowerStimulus` channel.
  - Lightweight `ScpiMeterPanel` and `PowerStimulusPanel` rendered in the exact [design-system.md](../../design-system.md) grammar (elevated cards, option-pill readouts, primary CTA, explicit `All Outputs OFF` safe-stop button).

---

## 4. Workstream P3.2 — Zero-Driver LAN/TCP Oscilloscopes

### 4.1 Drivers (`src/metrideck/instruments/scpi_scopes/`)
Two clean pure-Python SCPI scope drivers implementing `WaveformSource`, built over `TcpSocketTransport` (and optionally `VisaTransport` for USBTMC):

1. **Siglent HD Family (`siglent_hd.py`)**
   - Models: `siglent-sds800x-hd` (`SDS802X HD` / `SDS804X HD`, 2/4 ch, default TCP port `5025`), dialect-compatible with `SDS1000X HD`, `SDS3000X HD`, `SDS7000A`.
   - Waveform acquisition:
     - Read binary preamble (`:WAVeform:PREamble?`, 346-byte `WAVEDESC` struct) for `v_gain`, `v_offset`, `code_per_div`, `dt_s`, `trigger_delay`, `data_width` (8-bit or 16-bit 12-bit HD!), and `points`.
     - Chunked `:WAVeform:STARt` / `:WAVeform:POINt` / `:WAVeform:DATA?` reads for deep memory without socket timeouts.
     - Converts directly to MetriDeck `Capture` / `Trace` with exact `vdiv`, `voff`, `srate`, and `trigger_index`.
   - Remote setup read/write: channel on/off, `V/div`, offset, coupling, probe, bandwidth limit, timebase, memory depth, edge trigger source/slope/level/sweep, Run/Stop/Single/Auto.
   - Simulator: `FakeSiglentHD` answering exact SCPI + `WAVEDESC` binary blocks for full offline & `--demo` verification.

2. **Rigol DHO Family (`rigol_dho.py`)**
   - Models: `rigol-dho800` (`DHO802` / `DHO804` / `DHO900`, 2/4 ch, default TCP port `5555`).
   - Waveform acquisition:
     - `:WAV:SOUR CHANn`, `:WAV:MODE RAW` (or `NORM` for live), `:WAV:FORM WORD` (12-bit HD) / `BYTE`, `:WAV:PRE?` (10-field comma preamble: `format,type,points,count,xinc,xorig,xref,yinc,yorig,yref`), chunked `:WAV:START` / `:WAV:STOP` / `:WAV:DATA?`.
   - Remote setup read/write: matching channel, timebase, depth, and edge trigger controls.
   - Simulator: `FakeRigolDHO` answering exact Rigol SCPI + binary IEEE-488.2 blocks.

### 4.2 Shared `ScpiScopePanel` in Desk (`Waveforms` Tab)
- Reuses `setup_form.split()`, `setup_form.make_controls_toggle()`, `setup_form.titled(box, "CH1".."CH4", "ch1".."ch4", dark)`, `CaptureMeta`, `StatusRow`, and `WaveformView` — matching [design-system.md](../../design-system.md) identically.
- Automatically appears as a pill in the top horizontal `InstrumentList` strip (`● Siglent SDS804X HD · 192.168.1.50`) and as a lane in **All instruments (`BenchView`)**.
- Supports **Capture**, **Live** (`L`), **Save current frame**, **Depth**, and **Hide controls** with the exact same keyboard shortcuts and Library/Analyse/Report integration as Hantek and Fluke.

---

## 5. Workstream P3.3 — Large-Capture Storage & External Importers

### 5.1 Pluggable Capture Storage (`src/metrideck/storage/`)
- **Why:** `.npz` loads entire uncompressed arrays into RAM at once and becomes sluggish above ~2–5M points; CSV/Excel blow up completely at 8M–50M points.
- **Design:**
  - Introduce a thin `CaptureStore` dispatch layer (`npz`, `parquet`, `hdf5`):
    - **Default (`npz`):** Unchanged for captures `<= 1_000_000` points per channel (zero extra dependencies, 100% compatible with existing files).
    - **Parquet (`[parquet]`, `pyarrow`):** Columnar `time_index` / `ch1_v` / `ch2_v` + metadata schema (already an optional extra in `pyproject.toml`), with fast row-group slicing and ZSTD compression.
    - **HDF5 (`[hdf5]`, `h5py`):** Chunked datasets `/traces/ch1/volts` with `gzip`/`lzf` compression and HDF5 attributes for `srate`, `vdiv`, `voff`, `unit`, supporting slice-on-read for 50M-point captures.
  - **Library & Sidecar Compatibility:**
    - `CaptureRecord` keeps its `.json` sidecar; adds optional `"data_file"` / `"storage_format"` (`"npz"` | `"parquet"` | `"hdf5"`), defaulting to `"npz"` when absent.
    - `capture_fingerprint()` hashes `(file_size, created_iso, sha256(first_64KiB))` identically across all three formats.
    - CLI & Desk setting: `metrideck capture --format auto|npz|parquet|hdf5` (`auto` uses `npz` for `<= 1M` pts, `parquet` or `hdf5` if installed for larger records, falling back gracefully with a clear notice).
  - **Memory-Safe Reporting on Deep Captures:** Excel report builder caps raw CSV/sheet embedding or emits decimated chart arrays cleanly when `points > 500_000` while linking the full-resolution Parquet/HDF5 file.

### 5.2 External Capture Importers (`src/metrideck/importers/`)
Pure-Python parsers returning a standard `Capture` + extracted `settings` dict (`vendor`, `model`, `source_file`, `timebase`, `vdiv`, etc.):

| Format | Module | Supported Dialects |
| --- | --- | --- |
| **CSV** (`csv`) | `csv_import.py` | Auto-detects **Rigol** (`X,CH1,CH2,Start,Increment`), **Siglent** (`Second,Volt` + header block), **Tektronix** (`Record Length` / `Sample Interval` / `Horizontal Units` preamble), and generic `time_s,volts` (including MetriDeck's own CSV exports). |
| **Rigol `RG01` `.bin`** (`rigol-wfm`) | `rigol_wfm.py` | Pure-Python binary struct reader for Rigol `RG01` `.bin` captures (`DHO800/900/1000/4000`, `MSO5000`). Rigol `DS1000Z` `.wfm` (`01 FF FF FF`) is explicitly rejected and deferred pending hardware-exported fixtures. |
| **Tektronix `.wfm`** (`tek-wfm`) | `tek_wfm.py` | Pure-Python reader for Tektronix `WFM#003` (MSO/DPO/TBS/2/3/4/5/6 series) static + curve buffer headers. Legacy `:WFM#001`/`:WFM#002` files are explicitly rejected. |
| **Siglent `WAVEDESC`** (`siglent-bin`) | `siglent_bin.py` | Pure-Python reader for Siglent raw `WAVEDESC` (`.bin` / `.trc`) waveform captures. Siglent USB `.bin` v1.0 / v2.0 / v4.0 container formats are explicitly rejected and deferred pending hardware-exported fixtures. |

- **Unified Entry Points:**
  - **Python API:** `metrideck.import_capture(path, *, format="auto") -> ImportedCapture(capture, settings, format)`
  - **CLI:** `metrideck import <file> [--name ...] [--notes ...] [--format auto|csv|rigol-wfm|tek-wfm|siglent-bin]` (saves directly into the Library and prints the saved record path + channel summary; exit `0` ok, `2` parse/format error).
  - **Desk (`Library` tab):** **Import…** button beside **Open .npz…** (and `File → Import capture…`) opens a file picker filtered for `.csv`, `.wfm`, `.bin`, imports into the Library off the GUI thread, and selects the imported capture ready for **Analyse** and **Report**.

---

## 6. Phased Delivery & Verification Plan

Phase 3A naturally splits into three mergeable milestones (each independently testable and shippable):

| Milestone | Scope | Key Exit Criteria |
| --- | --- | --- |
| **3A-1 (Foundation)** | `TcpSocketTransport`, `SerialScpiTransport`, NI-VISA `backend` option, `drivers/protocols.py`, `drivers/loader.py`, `scpi_profile.py` + 5 bundled YAML profiles + `--fake` simulators, generalized `InstrumentSlot` & `registry.py`, `metrideck meter` & `metrideck psu` CLI, Meters tab integration | OWON XDM1041 (`FREQ` quirk) & Siglent SPD3303X (`300 ms` settle quirk + `safe_state`/`preserved()`) pass end-to-end tests in CLI, Python API, `pytest`, and Desk; zero regression across existing 4,180+ tests. |
| **3A-2 (LAN Scopes)** | `SiglentHD` & `RigolDHO` pure-TCP drivers + `FakeSiglentHD` / `FakeRigolDHO`, shared `ScpiScopePanel` in Waveforms + `BenchView`, `AddInstrumentDialog` LAN IP/port support | 2-ch and 4-ch Siglent HD & Rigol DHO run over TCP loopback simulator in CLI, API, `pytest`, and Desk Waveforms/BenchView (`1280×800` Dark & Light visually verified). |
| **3A-3 (Storage & Importers)** | Parquet + HDF5 `CaptureStore` backends (with 8M+ pt benchmark/test), CSV + Rigol `.wfm` + Tektronix `.wfm` + Siglent `.bin` importers + CLI `metrideck import` + Desk `Library → Import…` | Synthetic & fixture Rigol/Siglent/Tektronix captures import cleanly into Library → Analyse → Report; multi-megapoint Parquet & HDF5 captures round-trip cleanly with intact fingerprints. |

---

## 7. Open Decisions Before Implementation

1. **Order of milestones:** Start with **3A-1 (Driver Layer + YAML SCPI Profiles)** (recommended foundation), or ship **3A-3 (Importers & Large-Capture Storage)** first as a fast standalone win?
2. **YAML dependency:** Add `PyYAML` to core dependencies in `pyproject.toml` (recommended — shared by Phase 3A profiles and Phase 4 test plans), or keep YAML optional and use TOML-only in core?
3. **Target hardware priority:** Do you have a specific SCPI scope, DMM, or DC supply on your bench (or planned) that we should prioritize for live hardware verification alongside the simulators?
