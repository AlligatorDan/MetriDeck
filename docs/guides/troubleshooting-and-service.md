# Background Service, Hardware Setup & Troubleshooting

## 1. Sharing instruments through `metrideck service`

Because USB and serial instruments allow one owner at a time, `Scope.open()`, `metrideck`, the Desk app, and `pytest` coordinate automatically through the background **scope service** (`metrideck service`).

- Starts automatically on first use and exits 10 minutes after the last client disconnects.
- Shows a tray icon when `[gui]` is installed (green = free, amber = in use, red = last open failed); runs headless without PySide6 or with `--no-tray`. If the icon cannot be shown, `service.log` says so and the service goes on without it. With a supply, load or I/O board, its menu has **Safe State: switch everything off**.
- Ctrl+C in its terminal stops it in order, as `metrideck service --stop --force` does: what connected programs have on is switched off first. On Linux, `kill` (SIGTERM) and closing its terminal (SIGHUP; not with `nohup`) do the same. If that takes longer than 90 s after such a signal, the service ends anyway, and `service.log` says that something may still be on. `kill -9` ends it at once and switches nothing off.
- Each registered instrument has its own independent lock, so one script can hold a scope while another polls a meter or PSU.

```python
from metrideck import Scope

s = Scope.open()                # queues FIFO if another client holds the scope
Scope.open(wait_s=30)           # raise ScopeBusy after 30 s (default: wait forever)
Scope.open(direct=True)         # bypass the service (refused while service has clients)
Scope.open(share=True)          # hold only per call, or inside `with scope.transport.hold():`
                                # (threads: give each one a connection of its own)
```

- **Scopes and meters, polite release:** `scope.on_release_request(fn)` invokes `fn(requester)` on a background thread when another client clicks **Ask to release** in the Desk status bar. **Override** pre-empts the holder (`Preempted` on its next call).
- **Supplies, loads and I/O boards, wait or stop:** if a script controls the one you want to change, MetriDeck asks: **Wait until it is done**, **Stop the script**, or **Cancel**. Reading it, switching it off and **Safe State** never need to ask. What you clicked is not sent later by itself: once the instrument is free, its card says so, and you click again.
- **"... was stopped from the MetriDeck window at ..." (`ControlEnded`):** somebody has clicked **Stop the script**. What the script had on was switched off, supplies and loads first and then the outputs of its boards, also with `keep_outputs_on`. Its process goes on, and can still look and switch off, but nothing it changes is carried out any more. Start it again, or click **Allow again** at the top of the tab, for a notebook for example.
- **Supply and load outputs:** supplies and loads are switched only through the service's output engine. If a client crashes, is killed or is stopped, the service switches off the outputs it had switched on (after a crash not those of a program that opted out). If that fails, `metrideck status` shows which output may still be on, and nobody else may change the instrument until it is confirmed off. See [Outputs and safe state](cli-and-python-api.md#outputs-and-safe-state).
- **"... is controlled by ..." (`ControlDenied`):** one program at a time may change a supply or load. The message names the one in control: close it, or change something in the desktop and choose **Stop the script**. In Python, `override()` takes over a supply or load, and switches off what the other program had on.
- **"... ended this program's control" (`ControlEnded`):** somebody switched an output off or took over. Decide again: `regain_control()` in a script, a new click in the panel.
- **"... must be enabled again deliberately" (`SafeStateLatched`):** a Safe State was done. Nothing is switched on or changed until somebody rearms it: `rearm()`, `metrideck psu rearm`, or **Enable outputs again** in the panel.
- **"... is switched only through protected_outputs/6" or "... does not offer protected_outputs/6":** a program, or the running service, is from before this version. Update it, and restart the service (`metrideck service --stop`).
- **"... still answers for CH3, which may be on":** an output that cannot report itself was switched off, and a person has to say it is: `metrideck psu confirm-off --ch CH3` or **Confirm OFF** in the panel. After a Safe State this is needed before anything is changed, also after rearming.
- **"it reads ON again right after its OFF was confirmed" (log):** the OFF did not hold, or somebody pressed ON at the front panel within 3 s of it. MetriDeck switches the output off again, at most three times in 30 s. If the log then says "it keeps coming back on" and "not sent again by itself: look at it", look at the instrument: nothing may be changed until its OFF is confirmed.
- **An output is shown as on and still to be switched off after the connection was lost:** its OFF could not be delivered yet. It goes out by itself once the instrument can be reached again (the service tries after 1, 2, 5 and 10 s, then every 30 s). If the output stays on after that, the OFF arrived and did not work, or another unit answers at that address: look at the instrument, then switch it off, or use **Safe State**.
- **"not switched on: writing down what a restarted service must know takes long" (`Interrupted`):** the disk with the service directory was slow while something else was to be switched off, so that went first, and this ON (or setting) was not sent. Ask again. If it happens often, check that disk (`METRIDECK_SERVICE_DIR`).
- **"... was answered with ..., and then with ..." (log):** two replies in a row to the same question differed, so MetriDeck asked again. Once in a while is harmless: the value may just have changed. If it happens often, or ends with "no two answers in a row were the same", check the cable, and whether another program talks to the instrument.
- **"... MAY STILL BE ON" after stopping a script:** an output it had on could not be confirmed off. Look at it, switch it off or click **Confirm OFF**, then make your change. The service goes on trying meanwhile. (The same after `override()` in Python, whose `granted` is then `False`.)
- **I/O boards** follow the same rules, with messages of their own: see [When something does not work](bench-io.md#when-something-does-not-work). `metrideck io errors NAME` lists what went wrong lately, with what was sent and received.
- **Everything off at once:** `metrideck safe` switches off every supply, load and I/O board, whoever controls it, and names what may still be on ([details](bench-io.md#one-safe-state-for-the-whole-bench)). In the desktop it is the red **Safe State** button at the top right, on every tab.
- **The Safe State button cannot be clicked:** a question is open that has to be answered first, such as **Delete capture**. Answer it, or run `metrideck safe` in a terminal window, which works at any time. The popups about scripts, results and board checks do not get in its way.
- **"the MetriDeck window has its port open as a terminal":** somebody has clicked **Terminal only…** for that board in the I/O tab. Close that terminal. A Safe State takes the port back by itself.
- **LAN scopes and the service:** a script or the CLI that opened a LAN scope directly moves to the service once one is running. If the service does not answer, a LAN scope is not opened behind its back: stop it with `metrideck service --stop`, which names the process to end if it does not answer that either.
- **"When the service stops, this stays as it is: ...":** a supply or load is on, and an I/O board is connected, whose relays would open under load. `metrideck safe` switches everything off in the right order; then stop the service ([details](bench-io.md#one-safe-state-for-the-whole-bench)).
- **CLI flags & commands:** `metrideck --direct ...`, `metrideck --wait-scope S ...`, `metrideck status`, `metrideck service --status`, `metrideck service --stop [--force]`, `metrideck service --fake --no-tray`.
- **Paths (override via environment variables):**
  - Service logs: Windows `%LOCALAPPDATA%\MetriDeck\service\service.log` · Linux `~/.local/share/MetriDeck/service/service.log` (`METRIDECK_SERVICE_DIR`)
  - Instrument registry: Windows `%APPDATA%\MetriDeck\instruments.json` · Linux `~/.config/MetriDeck/instruments.json` (`METRIDECK_INSTRUMENTS`)
  - Desk settings: Windows `%APPDATA%\MetriDeck\metrideck.json` · Linux `~/.config/MetriDeck/metrideck.json` (`METRIDECK_DESK_CONFIG`)
  - Demo sandbox: Windows `%LOCALAPPDATA%\MetriDeck Demo` · Linux `~/.local/share/MetriDeck Demo` (`METRIDECK_DEMO_DIR`)
- **Cloud sync note:** Edit Library captures from one machine at a time and let both the data file (`.npz`/`.parquet`/`.h5`) and `.json` sidecar finish syncing before editing on another PC.

---

## 2. Hantek DSO2D15 WinUSB setup & rollback (Windows)

Zero-driver LAN scopes (Siglent HD, Rigol DHO) and serial instruments (Fluke, OpenLCR, OWON, Hantek 2C/2D handhelds with [hantek2xx2-fw](cli-and-python-api.md#hantek-2c2d-handhelds-with-hantek2xx2-fw)) need **no Zadig driver swap**. Only the Hantek DSO2D15 on Windows requires WinUSB:

### Install WinUSB
1. **Cable:** Plug the scope's rear USB port **directly into the PC** (USB 2.0 hubs frequently fail enumeration with Windows Code 43).
2. **Driver:** Run [Zadig](https://zadig.akeo.ie) → **Options → List All Devices** → select **DSO2D15** → install **WinUSB**.
3. **Verify:** Run `metrideck info`.

### Roll back to Hantek's stock USB driver
1. Connect and power on the **DSO2D15**.
2. Open **Device Manager** (`devmgmt.msc`) → expand **Universal Serial Bus devices**.
3. Right-click **DSO2D15** → **Uninstall device** → tick **Attempt to remove the driver for this device** (if shown) → confirm.
4. Unplug and reconnect USB (or reinstall Hantek's stock DSO2000 driver if you want Hantek's official desktop utility again).

---

## 3. Common failure recovery

- **Scope not found / Windows Code 43:** Plug the Hantek rear USB port directly into the PC (avoid hubs) and confirm **WinUSB** is installed for **DSO2D15** in Zadig.
- **Scope service unavailable:** Run `metrideck service --status`, inspect `service.log`, or press **Capture** in the Desk app to restart the service.
- **Instrument busy:** Check holders with `metrideck status` or the Desk status bar. For a scope or meter prefer **Ask to release**, and use **Override** only to interrupt a stuck client. For a supply, load or I/O board change something in the desktop: a popup then offers to wait for the script or to stop it. `metrideck service --stop --force` ends the use of every instrument.
- **Missed trigger (`NoTrigger`):** Switch Trigger Sweep from `normal` to `auto`, or verify trigger source and level match the signal.
- **Interrupted Hantek deep capture twice (double Ctrl-C):** One Ctrl-C waits for the transfer to finish cleanly. A second Ctrl-C leaves deep memory depth set; run one capture at that depth (e.g. `metrideck capture --points 400k --npz recover.npz`) to drain and restore the scope. Reopening USB alone is not reliable.
- **Filing a bug report:** Click **Help → Copy diagnostics** in MetriDeck (serial numbers, local paths, and service tokens are automatically redacted) and attach it to a [GitHub issue](https://github.com/AlligatorDan/MetriDeck/issues).

---

## 4. Uninstall

1. Stop any running background service:

   ```powershell
   metrideck service --stop --force
   ```

2. Uninstall the package:

   ```powershell
   python -m pip uninstall metrideck
   ```

3. Optionally remove local config, logs, demo sandbox, and saved data:
   - `%APPDATA%\MetriDeck` / `~/.config/MetriDeck`
   - `%LOCALAPPDATA%\MetriDeck` / `~/.local/share/MetriDeck`
   - `%LOCALAPPDATA%\MetriDeck Demo` / `~/.local/share/MetriDeck Demo`
   - `Documents\MetriDeck` *(back up your captures, logs, and reports first)*

---

## 5. Known limitations & Hantek firmware quirks

Detailed bench evidence lives in [`docs/hardware-notes.md`](../hardware-notes.md). Key Hantek DSO2D15 (`fw 3.0.0(230831.00)`) notes:

- **Unsupported on firmware `3.0.0`:** `WINdow` trigger, `HRESolution` acquisition type, and LIN trigger level are omitted. Horizontal position shifts only the front-panel display, not downloaded samples.
- **Commands that hang Hantek USB until power-cycled:** Uploading an ARB table that is not exactly 4096 points, writing `:SETUp:ALL?` replies back via `:SETUp:ALL`, `*RST`, or `:CALibrate:*`. Avoid these with `metrideck raw` (`upload_arb()` / `metrideck arb` always resample to 4096 valid points).
- **Built-in workarounds:** Waveform download uses `PRIVate:WAVeform:DATA:ALL?` (the documented command duplicates CH1); run/stop uses `:RUNning ON|OFF`; sample rate is taken from capture headers because `:ACQuire:SRATe?` is stale; dropped writes are handled via read-back and retry.
