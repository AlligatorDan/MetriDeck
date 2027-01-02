# Desktop Supplies, I/O Boards, and Safe State

This guide covers the bench-control features added in **MetriDeck `v0.5.0`**: the **Supplies & Loads** tab (`Ctrl+3`), the **I/O** tab (`Ctrl+4`) with its live terminal and Modbus register tools, sharing live outputs with scripts, the bench-wide **Safe State** button, logging supplies/loads/boards (`Ctrl+5`), and closing MetriDeck or stopping the service safely.

For writing YAML board description files, microcontroller firmware, Modbus maps, and CLI / Python / `pytest` commands, see **[I/O boards](bench-io.md)**. For the full output-engine rules and CLI commands for supplies and loads, see **[Outputs and safe state](cli-and-python-api.md#outputs-and-safe-state)** and **[Output Safety](../design/output-safety.md)**.

> [!WARNING]
> **Software cannot guarantee that an output is off.** If this PC, a USB cable, or the network fails, MetriDeck cannot send a command. Always use a hardware cut-off for anything that could cause harm, and give critical I/O boards their own firmware timeout (`keepalive`).

---

## Try everything in 30 seconds (`metrideck --demo`)

You can walk through every feature in this guide without real hardware:

```powershell
uvx --from "metrideck[gui]" metrideck --demo
# or, in an existing install:
metrideck --demo
```

Demo mode starts an isolated background service and library (`MetriDeck Demo`) so your real instruments and captures are untouched. Its simulated bench includes:

- A bench oscilloscope (**Hantek DSO2D15**), **Fluke 123**, **Fluke 199C**, and **FNIRSI LC1020E (OpenLCR)**.
- A simulated DC power supply (**Siglent SPD3303X-E**, `spd3303x`) and electronic load (**Siglent SDL1020X-E**, `sdl1020x`).
- Two simulated I/O boards: a serial text microcontroller (**Test fixture**, `fixture`, with `dut_power`, `fan`, `t_board`, `lid`, and a `move` command) and an RS-485 Modbus module (**Relay module**, `relays`, with `dut_power`, `heater`, `door`, and `t_sink`).
- A **Demo script** button in the top demo toolbar that launches a separate Python process (`demo_script.py`) which turns on `fixture:dut_power` and `spd3303x:CH1` (5.0 V / 0.5 A) for 60 s so you can test **Wait until it is done**, **Stop the script**, and **Safe State** live.

---

## Where things live (eight tabs)

MetriDeck separates measurement tools from live outputs with zero duplicated panels ([ADR 001](../adr/001-meter-workspace.md)):

| Shortcut | Tab | Role |
| --- | --- | --- |
| `Ctrl+1` | **Waveforms** | Bench oscilloscopes (**Hantek DSO2D15**, **Siglent HD**, **Rigol DHO**, **Hantek 2C/2D** with hantek2xx2-fw) and **All instruments** |
| `Ctrl+2` | **Meters** | **Live Watch Deck** (can also show supply/load tiles), **Fluke ScopeMeters**, **OpenLCR**, SCPI DMMs, the multimeter of a **Hantek 2C/2D** handheld |
| `Ctrl+3` | **Supplies & Loads** | Every DC power supply and electronic load on one page |
| `Ctrl+4` | **I/O** | One I/O board at a time: outputs, inputs, commands, live terminal / Modbus registers, and port tools |
| `Ctrl+5` | **Log** | Synchronized multi-instrument CSV/Parquet logging, including supplies, loads, and I/O boards |
| `Ctrl+6` | **Analyse** | Measurements, statistics, event search, and spectrum |
| `Ctrl+7` | **Report** | Excel (`.xlsx`) workbooks and linked data exports |
| `Ctrl+8` | **Library** | Saved/imported captures, groups, and log files |

The red **Safe State** button stays pinned at the top right across all eight tabs. `Ctrl+F12` does the same.

---

## Supplies & Loads (`Ctrl+3`)

Power supplies and electronic loads have their own tab instead of sharing space inside **Meters**. Every configured supply and load appears as a card on one page; clicking an entry in the top strip scrolls its card into view, and **+ Add instrument…** opens the instrument list dialog (or register one on the CLI with `metrideck instruments add siglent-spd3303x --address tcp://192.168.1.50:5025`).

![The Supplies & Loads tab with a simulated supply and load: switches, readouts and settings](../images/metrideck-demo-supplies.png)

### Reading state: `ON`, `OFF`, and `UNKNOWN`

- Cards poll through the background service once a second while the tab is open.
- Each output shows **ON**, **OFF**, or **UNKNOWN** strictly from what the instrument last confirmed.
- **UNKNOWN** means the instrument has not answered (or cannot report that channel), so the output **may still be on**. After a lost connection, the card notes what the output was and when it was last seen.
- Setpoint boxes follow the instrument's actual settings — including changes made by another program — until you start typing in a box.

### Changing settings and switching outputs on

- **Apply** sends **only the boxes you have changed**, never untouched starting values.
- **Read** asks the instrument immediately instead of waiting for the next poll.
- **ON** switches the output on at **exactly the settings currently shown in the boxes**, or refuses to switch on at all. If you typed a new voltage, current, or load level and have not applied it yet, MetriDeck asks you to **Apply** first.
- **Stale-click protection ("what changes under your hand is not done"):** every click refers to the state shown on the card when you clicked. If another program changed the settings, switched the output off, or triggered a Safe State while you clicked, the request does nothing; check the updated state and click again.
- An output whose settings cannot be read back is not offered **ON** in the panel (its **OFF** still works).

### Switching off, Safe State, and unreportable channels (CH3)

- **OFF** always works immediately, even when a Python script or CLI command controls the instrument.
- **All outputs OFF (Safe State)** on a supply, or **Input OFF (Safe State)** on a load, switches every output of that instrument off ahead of queued commands and **locks** it until you click **Enable outputs again** (or run `metrideck psu rearm` / `metrideck load rearm`).
- **An OFF or Safe State that could not be confirmed** stays visible on the output's row, for example as **ON (OFF not confirmed)**, for as long as that is so, also when the output is read again. The output may still be on: click **OFF** again or switch it off on the instrument. `metrideck status` and `metrideck psu status` / `load status` say it too.
- **Outputs that cannot report themselves** (for example, `CH3` on a Siglent SPD3303X-E) show what was last sent rather than a confirmed OFF. Once OFF has been sent, check the physical instrument and click **Confirm OFF** (or `metrideck psu confirm-off --ch CH3`). The same applies if a connection failed during switch-off or a readback contradicted a recent switch-on. After a Safe State, nothing on that instrument can be switched on again until every unconfirmed output is confirmed off.

---

## I/O (`Ctrl+4`)

The **I/O** tab is built for bringing up a fixture board, exercising relays/fans/actions, and diagnosing serial or Modbus issues. Pick a board in the top strip to work with it.

![The I/O tab with a simulated board: its outputs, inputs and commands, and the terminal beside them](../images/metrideck-demo-io.png)

### Adding a board and editing its description file

1. Click **+ Add board…** → **From a file…** and pick a YAML description file. MetriDeck validates the file, copies it into your MetriDeck profiles folder, and adds the board to the service.
2. If an already-configured board's file has an error or is missing, a banner at the top explains why. Click **Edit file** to fix it and **Look again** to re-check.
3. To update a working board's YAML file later, open the **⋯** menu and click **Edit file**. After you save changes in your text editor, **Use the new file** appears. Clicking it validates the file and reconnects using the updated definition (all outputs must be at their safe values and no other program may hold the board; if the new file has an error, the old one stays active).

### Connecting, disconnecting, and Arduino resets

- Selecting a board in the **I/O** tab connects it through the background service and keeps the connection open while you stay on the tab.
- **Note for AVR Arduinos:** opening the serial port usually resets the board. MetriDeck waits for `identify` (or `boot_delay_ms`) and then holds the port open so normal commands do not reset it again.
- Leaving the **I/O** tab releases the board's port after 30 s — **unless** an output is away from its safe value or another program is using it.
- Click **Disconnect** whenever you need the COM port back right away (for example, to upload new firmware from the Arduino IDE or PlatformIO). **Disconnect** is refused while an output is away from its safe value or another program holds the board. Click **Connect** once your upload finishes.

### Outputs, inputs, commands, and board Safe State

- **Outputs:** The large readout is always what the board **reported back**, never just what you clicked. Named outputs (such as `off` / `on`) switch with one click; numeric outputs (such as fan `%`) send when you click **Set** or press Enter. Whenever an output is away from its safe value, its safe value is highlighted in amber beside it. An output declared with `readback: none` reads `told on, cannot report itself`.
- **Inputs:** Displays either a value with its physical unit (e.g., `31.4 degC`, `closed`) or a named fault (`open`, `range`, `stale`) — never a misleading number in place of a fault.
- **Commands:** Actions defined under `actions:` in the YAML file appear with parameter boxes and a **Run** button.
- **All safe:** Sends every output on this board to its safe value immediately, whoever is in control, and locks the board until you click **Enable again**.

### Checking a finished board and inspecting errors

- **Check board…** runs the same verification sequence as `metrideck io check`: tick only the outputs that are safe to energize right now, then click **Start**. MetriDeck switches them, verifies readback, stops talking for the timeout window to confirm whether the board's firmware returns to its safe values on its own, and finishes with everything safe. **Stop** makes everything safe immediately. **Copy result** formats Markdown rows for bench-check tables.
- **Errors:** The latest error appears along the bottom of the board card. Click **All errors…** to inspect the last 100 errors — including exact sent and received lines (or hex bytes for Modbus) — and **Close** when done.

---

## Live terminal, Modbus registers, and Open a port…

### Text board terminal

Beside a text board's controls sits a live traffic pane backed by the service's last 2,000 messages (so you also see commands sent by a script before you opened the tab):

- `>` sent to the board
- `<` reply understood by the description file
- `?` line from the board that matched nothing in the file
- `!` communication or board error

Use **Hide routine polling** to focus on commands and changes, **Copy** or **Save…** to export the visible transcript, and **Clear** to clear the view. To send a line manually, type it and click **Send** (Up/Down arrow keys recall earlier lines).

> [!WARNING]
> **Description-file limits do not apply to typed lines, and MetriDeck cannot make safe anything the file does not describe.** A typed command such as `FAN 900` goes out verbatim. After every typed line, MetriDeck re-identifies the board and reads back every tracked output so **All safe** and crash cleanup cover any tracked output your line changed. If a typed line triggers a delayed or recurring change on a tracked output, MetriDeck treats it as an unexpected change and makes the whole board safe ([K55](../known-issues.md#io-boards)).

### Modbus register and coil inspector

For a `modbus-rtu` or `modbus-tcp` board, the right-hand pane shows register and coil fields instead of a text line:

- **Read** fetches up to 125 holding/input registers or 2,000 coils/discrete inputs starting at a 0-based address, displaying the 0-based index, conventional manual address (`40001` and up), raw value, and how your description file interprets any mapped channel. Reading works even while a script controls the module.
- **Write** writes raw register/coil values directly (without applying YAML `scale` or `offset`) while the desktop window holds control.

### Debugging without `identify` (`Terminal only…` and `Open a port…`)

- **Terminal only…** appears when a configured board fails to identify itself (wrong baud rate, wrong line ending, swapped wires, or new firmware). It borrows that port in raw mode so you can pick a baud rate / line ending and talk directly to the board — showing partial lines and non-printable bytes as `\x00` (a telltale sign of a baud mismatch).
  - While open, MetriDeck sends no polling or keepalive, scripts cannot use the board, and **nothing is made safe automatically**.
  - **Terminal only…** is refused if the service currently needs the port to make a left-on output safe, and a bench **Safe State** automatically reclaims the port and closes the terminal.
  - If you sent anything in **Terminal only…**, once you **Close** it and the board identifies again, MetriDeck puts every tracked output back to its safe value.
- **Open a port…** opens **any free COM port or TCP address** for text or Modbus inspection with no description file at all — useful when bringing up a brand-new microcontroller or module before writing YAML. Use `\r\n` for Arduino `Serial.println()`. Use **Open again** to reconnect after a drop, and **Close** to release the port.

---

## Sharing the bench with scripts (`Wait` / `Stop the script`)

The background service enforces **one controller at a time** on every supply, load, and I/O board. Other programs — including the desktop window — can always **read** status and **switch outputs off**, without asking.

For scopes and meters, the status bar still offers **Ask to release** and **Override**. For supplies, loads, and I/O boards, those controls are replaced by a dedicated safety popup whenever you try to change something that a running script or CLI session owns:

1. **Wait until it is done:** Keeps the script running untouched and shows a waiting banner on the card (**Do not wait** cancels waiting). When the script releases control, the card lets you know — **your earlier click is never replayed automatically**, so you inspect the live state and click again.
2. **Stop the script:** Revokes the script's control immediately and makes everything that script switched on safe — **supplies and loads off first, then its I/O boards** (even if the script opened them with `keep_outputs_on`). The script receives an error on its next command, and its OS process is **not killed** so `pytest` can still finish its report or a Jupyter notebook stays alive.
3. **Cancel:** Closes the popup and changes nothing.

If you stopped an interactive session (such as a Python REPL or notebook) and want to let it control instruments again without restarting it, click **Allow again** in the banner at the top of the tab.

> [!TIP]
> In `metrideck --demo`, click **Demo script** in the top demo bar, switch to **Supplies & Loads** (`Ctrl+3`) or **I/O** (`Ctrl+4`), and try toggling `spd3303x` `CH1` or `fixture` `dut_power` to see the **Wait / Stop the script** flow in action.

---

## One Safe State for the whole bench

Clicking the red **Safe State** button at the top right, or pressing `Ctrl+F12` in any window of MetriDeck (or running `metrideck safe` / `metrideck.bench_safe_state()`) commands **every supply, load, and I/O board** into its safe state in one action, with no confirmation dialog, regardless of which program is in control.

### Switch-off order

To avoid opening fixture relays under live load while never stalling indefinitely on a dead power supply:

1. **First, in parallel:** every power supply output OFF, every electronic load input OFF, and every I/O board output marked `when: now` (such as cooling fans going to 100%).
2. **Second:** all remaining I/O board outputs (such as `dut_power` relays) go to their safe values as soon as all supplies and loads answer, or **after 2 seconds at the latest**.

### Result window and re-enabling

After the button runs, the **Safe State** result window lists every output — placing anything that **may still be on** or requires physical confirmation at the top — along with an **Enable again** button for each instrument (matching `metrideck psu rearm`, `metrideck load rearm`, and `metrideck io rearm`). Nothing on a locked instrument can be switched on or changed until it is re-enabled, even across a service restart.

> [!IMPORTANT]
> **While a question is open** that has to be answered first (such as **Delete capture**), or while you choose a file or folder, a **Safe State** button stands right below that window, and `Ctrl+F12` works too. For that, MetriDeck uses a file window of its own instead of the one of Windows as soon as the instrument list has a supply, a load or an I/O board.

**While MetriDeck is closed or behind another program:** right-click the icon of the service in the notification area and choose **Safe State: switch everything off**. It asks no question, and a window says what became of each output. Enable the instruments again in MetriDeck or on the command line.

### What is on

Beside the button stands how many outputs are on, such as **2 on, 1 may be on**: outputs of supplies and loads that are on, and outputs of I/O boards that are not at their safe value. Point at it to see which ones and who switched them. Click it to go there. If nothing stands there, MetriDeck knows of none. That does not prove that everything is off: it cannot know about an output that nobody has read or switched yet. The signal generator of the Hantek is not counted, as a Safe State does not switch it.

---

## Logging supplies, loads, and I/O boards (`Ctrl+5`)

The **Log** tab and `metrideck log` now treat supplies, loads, and I/O boards as first-class columns alongside oscilloscopes, ScopeMeters, OpenLCR, and SCPI DMMs:

- Tick any supply/load readout (e.g., `spd3303x:CH1.voltage`, `spd3303x:CH1.current`, `sdl1020x:current`) or I/O channel (e.g., `fixture:t_board`, `fixture:lid`, `fixture:fan`).
- **Named-value triggers (`is`):** In **Correlation triggers** (or CLI `--trigger`), match named I/O board states directly — for example, `fixture:lid is open:bookmark` to bookmark a log row or trigger a synchronized oscilloscope capture into the same Library group whenever an enclosure lid opens.
- **Periodic waveforms:** If **Waveforms** (or `--waveform-every`) is enabled on a mixed log whose first ticked columns are a supply, load, or board, MetriDeck automatically takes the periodic waveform from the first scope or ScopeMeter in the log's readings.

See **[Logging, Storage & Importers](logging-storage-and-importers.md)** for presets, CSV/Parquet export, and CLI syntax.

---

## Closing MetriDeck and stopping the service safely

### Closing the desktop window

When you close MetriDeck, it checks for active outputs before exiting:

- It lists **supplies and loads that may be on** (including ones controlled by a running script) and **I/O board outputs away from their safe values** (skipping boards controlled by another running program or window).
- **Yes:** switches listed supplies and loads off first, then makes the listed boards safe, and closes once confirmed. If an output cannot be confirmed off, the window stays open and names it.
- **No:** closes the window without switching outputs off. It looks once more first, and asks again if something else has been switched on while the question was open.
- **Cancel:** keeps MetriDeck open.

It also asks while the signal generator of the Hantek is on.

Closing does not block other scripts, so one can still turn something on after that last look ([K19](../known-issues.md#supplies-and-loads)).

### Stopping the background service (`metrideck service --stop`)

When the service stops, connected I/O boards are always put into their safe state, while a supply or load that a script exited cleanly and left on stays on. That could open a board relay under load, so:

- `metrideck service --stop` **refuses** if a supply or load would stay on while an I/O board is connected, and the system tray menu asks first ([K46](../known-issues.md#io-boards)).
- Run **`metrideck safe`** first (switching supplies/loads off before relays), and then stop the service — or pass `metrideck service --stop --force` if you intend to stop anyway.

### Clearing an unreachable removed instrument (`metrideck instruments forget`)

If you remove a supply, load, or I/O board from your instrument list while an output may still be on — or a USB board moves to a different COM port — `metrideck status` and `metrideck safe` keep warning you about it. Once you have physically verified the instrument is off and safe, clear the record with:

```powershell
metrideck instruments forget COM7 --model bench-fixture
```

---

## Hardware verification status

- **Checked on real USB boards (CLI readback, 2026-12-26):** Arduino Mega 2560 (text protocol and Modbus RTU with `boot_delay_ms: 2000`) and STM32 Nucleo-F446RE (text protocol) passed `io try`, `io status`, wrong-profile refusal, and `io check` timeout readback through the Windows service without external wiring. The Nucleo passed again on 2026-12-29 with its current core. See [Checked on the bench](bench-io.md#checked-on-the-bench).
- **Simulator-verified only so far:** The **Supplies & Loads** tab, **I/O** tab, bench-wide **Safe State** on real hardware, external relays/loads/LEDs, timed service/cable-cut checks, Raspberry Pi Zero (text/Modbus TCP), and all DC supplies and electronic loads. Open gaps are tracked in **[Known Issues](../known-issues.md)**.
