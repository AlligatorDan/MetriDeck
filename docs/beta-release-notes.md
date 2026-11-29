# Scope Desk & hantek_dso2000 — Windows Public Beta Release Notes (Draft)

> Draft for the Windows beta. Publish after the GitHub Actions release checks and physical DSO2D15 bench verification pass.

Project code and documentation are licensed under [MIT](../LICENSE).

## Compatibility

| Component | Tested target | Notes |
| --- | --- | --- |
| Operating system | Windows 11 (x64) | Record exact Section 4 bench Windows build before tagging |
| Python | 3.10+ (tested on 3.10.11) | Record exact Section 4 bench Python version before tagging |
| Oscilloscope | Hantek **DSO2D15** | Other DSO2000 models are untested |
| Firmware | `3.0.0(230831.00)` | Other firmware versions are untested |
| USB driver | WinUSB via Zadig | Direct rear USB port to PC (avoid USB 2.0 hubs — Code 43) |

## Release artifacts

Attach both artifacts from the passing Windows release CI run (`hantek-dso2000-dist`):
- `hantek_dso2000-0.1.0-py3-none-any.whl` — universal Python wheel (includes packaged `scope_desk.ico` and offline `help.html`)
- `hantek_dso2000-0.1.0.tar.gz` — source distribution

## Quick install

### Try without hardware (Demo mode)

```powershell
python -m pip install "hantek_dso2000-0.1.0-py3-none-any.whl[gui]"
scope-desk --demo
```

Runs an isolated simulated oscilloscope service and separate demo library so you can walk through capture, 10 µs glitch detection (`Analyse -> Find events -> Pulses -> Narrower than 20u`), and Excel export without connecting hardware.

### Install Scope Desk (with DSO2D15)

1. Connect the DSO2D15 rear USB port directly to the PC and install **WinUSB** with [Zadig](https://zadig.akeo.ie) (**Options → List All Devices → DSO2D15 → WinUSB**).
2. Install the release wheel:

   ```powershell
   python -m pip install "hantek_dso2000-0.1.0-py3-none-any.whl[gui]"
   ```

3. Verify USB access with `dso info`, then launch `scope-desk`.

### CLI / Python API / pytest plugin only (no Qt)

```powershell
python -m pip install hantek_dso2000-0.1.0-py3-none-any.whl
# optional matplotlib PNG plotting:
python -m pip install "hantek_dso2000-0.1.0-py3-none-any.whl[plot]"
```

## What's included in this beta

- **Capture integrity:**
  - Frozen-frame provenance is preserved in `.npz` captures and shown as **Frozen frame** in Capture, Analyse, CLI output, and Excel reports (legacy files without the field display **Unknown**). Capture-derived metadata is kept distinct from current panel readings.
  - Cross-process OS-backed per-capture locking protects sidecar edits, renames, analyses, and deletes across Scope Desk instances in the same Windows session, with actionable lock errors and cloud-sync guidance.
  - New capture timestamps are stored timezone-aware and sorted by a consistent instant alongside legacy local timestamps.
- **First-run experience and usability:**
  - Isolated `scope-desk --demo` mode with a bundled 10 µs glitch sample and step-by-step toolbar guide.
  - Actionable connection and capture feedback (missing scope, service unavailable, busy, waiting for trigger, transferring, saving, and cancellation recovery) plus **Help → Copy diagnostics** (sanitized).
  - Readable analysis labels and units, THD fundamental explanation, click-to-jump event rows, **Save current frame** during Live view, and compact-layout checks for Windows display scaling.
- **Packaged offline Help & verified Windows packaging:**
  - **Help → User guide** opens a packaged offline guide bundled inside the installed wheel (with an optional **Open in browser** action).
  - Automated Windows release CI tests, builds wheel and sdist, checks sdist-to-wheel rebuild, and verifies both CLI-only and `[gui]` clean-environment installs outside the checkout.

## Known limitations

- Tested only on a Hantek DSO2D15 running firmware `3.0.0(230831.00)` on Windows.
- Firmware features omitted because they do not work on `3.0.0`: `WINdow` trigger, `HRESolution` acquisition type, and LIN trigger level. Math/FFT, cursors, mask, display settings, ROLL/XY modes, and protocol decode are not covered.
- USB bulk throughput is ~26 kB/s (~40 s per million samples per channel). Interrupting a deep capture twice can require one recovery capture at the interrupted depth (see README Troubleshooting).
- Cloud-synced library folders (e.g. OneDrive) should be edited from one computer at a time after both `.npz` and `.json` files finish syncing.
- Uninstall and WinUSB driver rollback steps are documented in `README.md` and in Scope Desk's **Help → User guide**.

## Reporting issues

Use the **Bug report** issue template and paste the output from Scope Desk's **Help → Copy diagnostics** (which excludes serial numbers, local paths, and service tokens).
