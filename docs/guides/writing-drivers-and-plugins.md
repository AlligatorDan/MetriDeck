# Writing Instrument Drivers & Plugins

MetriDeck supports two ways to add new bench instruments — both are **headless-first** (zero `PySide6` imports) and automatically integrate with the CLI (`metrideck drivers list`, `metrideck meter`, `metrideck psu`, `metrideck log`), Python API, background service (`InstrumentSlot`), and Desk UI (**+ Add instrument…** and **Meters**):

1. **Declarative YAML SCPI Profiles** *(no Python code required)* — ideal for standard SCPI or text-serial **bench DMMs** (`scalar_meter`), **programmable DC power supplies** (`power_stimulus`), and **electronic DC loads** (`electronic_load`), including real-world firmware quirks (settling delays, scaling bugs, bitmask status registers, overload tokens).
   **A board of your own** with relays, fans or sensors (Arduino, STM32, Raspberry Pi, Modbus module) is also described by a YAML file in the same folder, with `archetype: io`. Its keys are different, and are in the guide [I/O boards](bench-io.md#the-description-file).
2. **Python Driver Plugins** (`metrideck.drivers` entry points) — for stateful, binary, or non-standard protocols (e.g., oscilloscopes with binary waveform blocks, custom USB/serial framing, or specialized sweep workflows).

---

## 1. Declarative YAML SCPI Profiles

### Where profiles are loaded from (precedence order)

On startup (or `REGISTRY.reload()`), `DriverRegistry` loads drivers in this order (later sources override earlier ones, except built-in core models in `MODELS`, which are always reserved):

1. Built-in SCPI oscilloscopes (`siglent-sds800x-hd`, `siglent-sds802x-hd`, `rigol-dho800`, `rigol-dho802`, `hantek-2xx2`)
2. Bundled YAML profiles in `src/metrideck/drivers/profiles/*.yaml`
3. User YAML profiles in your local profiles folder:
   - **Windows:** `%APPDATA%\MetriDeck\profiles\`
   - **Linux:** `~/.config/MetriDeck/profiles/`
   - **Override:** set `METRIDECK_PROFILES_DIR=/path/to/profiles`
4. Installed Python entry-point plugins under `[project.entry-points."metrideck.drivers"]`

Drop any `.yaml` or `.yml` file into your user profiles folder and run `metrideck drivers list` to verify it is discovered immediately.

### Complete YAML profile schema (`format: 1`)

| Top-level key | Required | Description |
| --- | --- | --- |
| `format` | Yes | Schema version; must be `1`. |
| `id` | Yes | Unique lowercase slug (`^[a-z0-9][a-z0-9-]{0,47}$`), e.g. `keysight-34461a`. |
| `display_name` | Yes | Human-readable label shown in the CLI and Desk UI. |
| `archetype` | Yes | One of `scalar_meter`, `power_stimulus`, `electronic_load`. (`io` is for I/O boards. Their keys are in [their own guide](bench-io.md#the-description-file), not in this table.) |
| `connection` | Yes | One of `tcp` (raw LXI socket), `serial` (USB-serial / RS-232), or `visa` (`pyvisa-py` / NI-VISA). |
| `default_port` | Optional | Default TCP port (e.g. `5025` for SCPI LAN). |
| `baudrate` | Optional | Serial baud rate (default `115200`). |
| `dtr` | Optional | Explicit serial DTR flag (`true` / `false`) if needed by the USB-UART bridge. |
| `eol` | Optional | Line terminator string (default `"\n"`). |
| `idn_match` | Optional; **required** for a supply or load | Regex matched against `*IDN?` on connect (bypassed if `skip_idn_check: true` in instrument options, except for a supply or load, which is always checked so that the wrong instrument at its address is never switched). |
| `tested_firmware` | Optional | Exact firmware string verified on real hardware, or `null` for protocol-compatible / untested profiles. |
| `pacing_ms` | Optional | Minimum delay in milliseconds between consecutive SCPI commands. |
| `channels` | Optional | List of output channel names for `power_stimulus`, e.g. `["CH1", "CH2"]`. |
| `switch_only_channels` | Optional | Outputs that can be switched but neither set nor measured, e.g. `["CH3"]` on an SPD3303X. `safe_state()` switches them off too. |
| `readings` | Optional | Exposed reading field names for logging & watch deck (defaults: `["primary"]` for DMMs, `CHn.voltage`/`CHn.current` for PSUs, `["voltage", "current", "power"]` for loads). |
| `functions` | Optional | Map of meter function names to SCPI strings (e.g. `VDC: "CONF:VOLT:DC"`). |
| `modes` | Optional | Map of load modes (`CC`, `CV`, `CR`, `CP`) to SCPI mode strings. |
| `limits` | Optional; **required** for a supply or load | Safety setpoint bounds per channel or `default` (`v_max`, `i_max`), or per load mode (`max`). A supply needs both bounds for every channel it can set (directly or through `default`), a load a `max` for every mode. A supply or load profile with a missing bound, or any other name here, is refused. |
| `commands` | Yes | Mapping of logical command names to `CommandSpec` objects (see below). |
| `safe_state` | Optional | `outputs: off` for a supply, `input: off` for a load. `off` is the default and the only value accepted. |
| `late_command_window_ms` | Optional | Supply or load: how long an ON whose connection failed may still take effect, so how long a Safe State waits before it reports that output off (default `3000`). |
| `notes` | Optional | Freeform notes documenting firmware behavior and hardware verification status. |

A `power_stimulus` profile must define `set_output` and an `electronic_load` profile `set_input`, each with a `write` that contains `{on_off}` or `{on_10}` (and `{ch}` if there are several channels). Give the instrument's state query as well, as that command's `query` or as `read_output_state` / `read_input_state`: without one, MetriDeck can send OFF but never confirm it.

### `commands` entry options & quirk hooks

Each entry under `commands:` supports:

- `write` / `query`: SCPI template strings. Allowed placeholders (validated at load time): `{ch}`, `{value}`, `{on_off}` (`ON`/`OFF`), `{on_10}` (`1`/`0`), `{mode}`, `{cmd}`. A supply with more than one entry in `channels` needs `{ch}` in the commands and queries of its settings and readings. For a setting of a supply or load, give `{value}` as many decimals as the instrument keeps (`{value:.2f}` for steps of 10 mV). MetriDeck does not send a setting again that the instrument already has, and it compares the number as it would be sent. With more decimals than the instrument keeps, a setting that reads back as before counts as doubtful, and for `late_command_window_ms` (3 s by default) nothing is changed or switched on.
- `unit` / `mode`: Physical unit (`"V"`, `"A"`, `"Hz"`, `"Ω"`, `"W"`) and mode label attached to returned `Measurement` objects.
- `settle_ms`: Extra wait after this write (e.g. `300` ms after Siglent SPD `OUTPut` relay toggles).
- `regex`: Optional capture group regex to extract a numeric value from non-standard replies.
- `scale` / `offset`: Linear transform applied to parsed values (`value * scale + offset`).
- `quirks`: List of conditional overrides gated on `*IDN?` regex, e.g. applying `scale: 0.001` only on affected firmware revisions.
- `overload_pattern` / `overload_threshold`: Regex (e.g. `"^\\s*(?:OL|NON)"`) and numeric threshold (default `9.0e36`) mapping meter overload replies to `Measurement(value=None, overload=True)`.
- `readback_verify` / `verify_tol`: When `true`, queries back after `write` and verifies the setpoint within `verify_tol` (default `1e-2`), rejecting unparseable readbacks. For a supply, `verify_tol` is the instrument's resolution: a readback may be that much below the request, but only half as much above it.
- `bitmask`: Map of channel name → bit index for decoding hex status words (e.g. Siglent `SYSTem:STATus?`).

### Example 1: Bench DMM with a conditional firmware quirk (`owon_xdm1041.yaml`)

```yaml
format: 1
id: owon-xdm1041
display_name: OWON XDM1041 (DMM)
archetype: scalar_meter
connection: serial
baudrate: 115200
idn_match: "(?i)OWON.*XDM1041"
tested_firmware: null
pacing_ms: 40
readings: ["primary"]

functions:
  VDC: "CONF:VOLT:DC"
  VAC: "CONF:VOLT:AC"
  FREQ: "CONF:FREQ"

commands:
  identify:
    query: "*IDN?"
  set_function:
    write: "{cmd}"
    settle_ms: 120
  read_primary:
    query: "MEAS1?"
    overload_pattern: "^\\s*(?:OL|NON)"
  read_freq:
    query: "MEAS:FREQ?"
    unit: "Hz"
    mode: "Hz"
    scale: 1.0
    quirks:
      - idn_match: "(?i)OWON.*XDM1041.*V3\\.[0-8](?:\\.|$|[^0-9])"
        scale: 0.001
    overload_pattern: "^\\s*(?:OL|NON)"
```

### Example 2: Programmable DC Power Supply (`siglent_spd3303x.yaml`)

```yaml
format: 1
id: siglent-spd3303x
display_name: Siglent SPD3303X-E (PSU)
archetype: power_stimulus
connection: tcp
default_port: 5025
idn_match: "(?i)Siglent.*SPD3303"
tested_firmware: null
pacing_ms: 50
channels: ["CH1", "CH2"]
switch_only_channels: ["CH3"]

limits:
  CH1: { v_max: 32.0, i_max: 3.2 }
  CH2: { v_max: 32.0, i_max: 3.2 }

commands:
  identify:
    query: "*IDN?"
  set_voltage:
    write: "{ch}:VOLTage {value:.4f}"
    query: "{ch}:VOLTage?"
    unit: "V"
    settle_ms: 100
    readback_verify: true
  set_current:
    write: "{ch}:CURRent {value:.4f}"
    query: "{ch}:CURRent?"
    unit: "A"
    settle_ms: 100
    readback_verify: true
  set_output:
    write: "OUTPut {ch},{on_off}"
    settle_ms: 300
  read_output_state:
    query: "SYSTem:STATus?"
    bitmask: { CH1: 4, CH2: 5 }
  read_voltage:
    query: "MEASure:VOLTage? {ch}"
    unit: "V"
  read_current:
    query: "MEASure:CURRent? {ch}"
    unit: "A"

safe_state:
  outputs: off
```

See all five bundled reference profiles in [`src/metrideck/drivers/profiles/`](../../src/metrideck/drivers/profiles/).

### Testing a YAML profile immediately (no hardware needed)

Every valid YAML profile automatically gets a deterministic `--fake` simulator:

```powershell
metrideck drivers list
metrideck meter read my-dmm --fake
metrideck psu status my-psu --fake
metrideck psu set my-psu --channel CH1 --voltage 5.0 --current 0.5 --on --fake
```

---

## 2. Python Driver Plugins (`metrideck.drivers`)

When your instrument uses binary waveform transfers, stateful framing, or non-SCPI commands, publish a Python package (or add a module) exposing one or more `DriverRegistration` objects via the `metrideck.drivers` entry-point group.

### Step 1: Implement a capability protocol (zero Qt imports)

Implement one or more `@runtime_checkable` protocols from `metrideck.drivers.protocols`:

| Protocol | Required interface |
| --- | --- |
| `ScalarMeter` | `reading_fields: tuple[str, ...]`, `read_measurements() -> dict[str, Measurement]`, `close()` |
| `PowerStimulus` | `channels`, `set_voltage()`, `set_current()`, `set_output()`, `read_output() -> PowerReading`, `safe_state()`, `close()` |
| `ElectronicLoad` | `set_mode()`, `set_level()`, `set_input()`, `read_input() -> LoadReading`, `safe_state()`, `close()` |
| `WaveformSource` | `channels`, `capture(channels=None, **kwargs) -> Capture`, `settings()`, `set_settings()` |
| `LcrSweeper` | `measure()`, `close()` |
| `SignalGenerator` | `set_output(on: bool)`, `safe_state()` |

You can reuse MetriDeck's built-in transports (`TcpSocketTransport`, `SerialScpiTransport`, `VisaTransport`, `FakeScpiTransport`) from `metrideck.transport`.

### Step 2: Return a `DriverRegistration` factory

```python
from metrideck.drivers.loader import DriverRegistration
from metrideck.drivers.protocols import Measurement
from metrideck.instruments.models import ModelDescription
from metrideck.transport import TcpSocketTransport


class AcmeMeterDriver:
    reading_fields = ("primary",)

    def __init__(self, transport):
        self.transport = transport

    @classmethod
    def open(cls, endpoint=None, *, fake=False, timeout_ms=3000, options=None, instrument_id=None):
        if fake:
            return FakeAcmeMeterDriver()
        tr = TcpSocketTransport.open(str(endpoint), default_port=5025, timeout_ms=timeout_ms)
        return cls(tr)

    def read_measurement(self, field: str = "primary") -> Measurement:
        raw = self.transport.query("MEAS:VOLT:DC?").strip()
        return Measurement(value=float(raw), unit="V", mode="V DC", raw=raw)

    def read_measurements(self) -> dict[str, Measurement]:
        return {"primary": self.read_measurement("primary")}

    def close(self) -> None:
        self.transport.close()


def register_drivers() -> list[DriverRegistration]:
    model = ModelDescription(
        id="acme-dmm100",
        display_name="Acme DMM100",
        connection="tcp",
        channels=(),
        captures=frozenset(),
        readings=("primary",),
        actions=frozenset({"meter", "log"}),
        has_generator=False,
        decodable_setup=False,
        addable=True,
        tested_firmware=None,  # set to exact firmware string once hardware-verified
        capabilities=frozenset({"scalar_meter"}),
    )
    return [
        DriverRegistration(
            model=model,
            open_link=lambda cfg: TcpSocketTransport.open(str(cfg.address), default_port=5025),
            open_driver=AcmeMeterDriver.open,
            fake_factory=lambda: AcmeMeterDriver.open(fake=True),
            source="plugin:acme-dmm100",
            default_port=5025,
        )
    ]
```

> **Note:** Your entry point can return a single `DriverRegistration`, a `ScpiProfile`, or a list/tuple of them. Broken plugins are logged and isolated so they never crash MetriDeck startup.

### Step 3: Declare the entry point in `pyproject.toml`

```toml
[project.entry-points."metrideck.drivers"]
acme_dmm100 = "acme_metrideck_plugin:register_drivers"
```

After `pip install -e .`, verify discovery:

```powershell
metrideck drivers list
metrideck --json meter read acme-dmm100 --fake
```

### Step 4: Verification checklist for contributing a driver or profile

Before opening a pull request against `AlligatorDan/MetriDeck`:
1. **Zero Qt leakage:** Verify importing your driver does not import `PySide6` (see `tests/drivers/` and `tests/storage_importers/`).
2. **Honest hardware status:** Keep `tested_firmware: null` (or `None`) unless verified on physical hardware; if tested on hardware, record the exact firmware string and any observed quirks in [`docs/hardware-notes.md`](../hardware-notes.md).
3. **Safe state:** Any stimulus driver (`PowerStimulus`, `ElectronicLoad`, `SignalGenerator`) must implement `safe_state()` so outputs turn off on errors or test exit. Supplies and loads deliberately have no `preserved()` ([why](../design/output-safety.md#deliberately-out-of-scope-preserved)). `safe_state()` returns a `SafeStateResult` for each output: without one, `metrideck psu safe` reports that the output may still be on. **Only YAML profiles are switched through the service's output engine** (one program in control, decisions refused once something changed, Safe State latched until rearmed, outputs of a crashed program switched off). A Python plugin for a supply or load gets none of this: it does its own switching, and has to switch off what it left on itself.
4. **Offline tests:** Include deterministic `--fake` / loopback tests covering normal reads, overload/error replies, and any firmware quirks.
