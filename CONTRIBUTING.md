# Contributing to MetriDeck

**MetriDeck** is an open-source Python bench automation suite for electronics test instrumentation (oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instruments, and bench fixtures). Thanks for your interest in contributing. User-facing installation from release artifacts lives in [README.md](README.md); this guide covers local development checkouts, tests and packaging.

## Development setup (editable install)

MetriDeck targets Python 3.12 to 3.15 on Windows 11 (x64) and Linux; 3.14 is the main version. CI runs the simulator tests with 3.12 and 3.14 on Windows, and with 3.15 on Linux. One more job installs exactly the oldest packages that `pyproject.toml` allows: if you need something newer from a package, raise its limit there. A change of nothing but documents (`docs/` and the `.md` files of the main folder) runs only the tests that read them, and the package build. From a clone of the repository (`https://github.com/AlligatorDan/MetriDeck`):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[plot,gui,fluke,dev]"
```

For CLI/library work without Qt, install without `gui`:

```powershell
python -m pip install -e ".[plot,dev]"
```

You can launch MetriDeck directly from a checkout with `metrideck` (or `metrideck --demo`), `metrideck-gui`, `python -m metrideck`, `python -m metrideck.desk`, or double-clicking `launch_metrideck.pyw`.

## Running tests

### Non-hardware suite (default)

`pyproject.toml` sets `addopts = "-m 'not hardware'"`, so plain `pytest` runs only simulator and unit tests without touching USB:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -n auto --dist loadscope
```

After a change of the output engine (`src/metrideck/outputs`), run its whole [fault model](docs/design/output-safety.md#fault-model-what-the-rules-hold-against) as well; the suite above does a tenth of it. It takes from a minute (24 cores) to ten:

```powershell
$env:METRIDECK_FAULTS = "all"
python -m pytest -n auto tests/outputs/test_fault_model.py
```

### Simulator board-test examples

```powershell
python -m pytest examples -v --metrideck-fake
```

### Real hardware suite (DSO2D15 bench)

Bench wiring: **CH1** on the scope's 1 kHz square-wave calibration output, **CH2** connected to the built-in waveform generator output.

```powershell
python -m pytest -m hardware -v
```

Slow deep-capture tests (4M/8M transfers taking several minutes) are marked `slow`; exclude them during fast iteration with `-m "hardware and not slow"`.

### Real hardware suite (Fluke ScopeMeters)

These tests are skipped unless a variable names the port of the meter. Put it in scope mode, with AUTO off for the settings test and no TrendPlot recording. The settings test saves the setup first and loads it again at the end; it takes about 5 minutes on a 199C.

| Meter | Variable | Tests in `tests/hardware` |
| --- | --- | --- |
| Fluke 123 | `METRIDECK_FLUKE_PORT` | `test_fluke123_hw.py`, `test_hw_fluke_set.py` |
| Fluke 199C | `METRIDECK_HW_199C_PORT` | `test_hw_199c.py`, `test_hw_199c_depth.py`, `test_hw_fluke_set.py` |
| Fluke 190-202 | `METRIDECK_HW_190_PORT` | `test_hw_190_202.py`, `test_hw_fluke_set.py` |

```powershell
$env:METRIDECK_HW_199C_PORT = "COM6"
python -m pytest -m hardware tests/hardware/test_hw_199c.py tests/hardware/test_hw_fluke_set.py -v -rs
```

### Reporting a hardware check

If you have an instrument from the untested list in the [README](README.md#protocol-compatible--untested-hardware), the [hardware verification form](https://github.com/AlligatorDan/MetriDeck/issues/new?template=hardware_verification.yml) says what to run and what to send. A model moves to **Tested hardware** only with its exact firmware version and a report behind it.

### A real supply or load

No supply or load profile has been checked on real hardware yet. `tools/bench_outputs.py` goes through it step by step with a person at the instrument: whether it answers as its profile says, how fast its report follows a switch, and what happens when a script or the service is killed, a cable is pulled, or ON is pressed at the front panel. It sets 3.3 V / 0.1 A (`--volts`, `--amps`), or 0.05 A on a load, and asks what you see instead of trusting the instrument. Nothing is switched on while the instrument says that it is set to more than 5 V or 0.5 A.

- Before anything is sent it asks about the wiring, one question at a time. A supply gets nothing but a multimeter, set to volts and with its leads in the sockets for volts. A load gets nothing, or a source at 3.3 V with a low current limit that stays off until the script asks for it.
- Whichever steps you choose, it first switches every output off and asks you about each one, and about independent mode on a supply with several channels. Before the first step that switches on, one ON and OFF is compared with the multimeter.
- Before every ON the supply itself has to say, twice in a row, that its outputs are independent and that no timer is on.
- Only a clear yes counts. With "no", "can't tell" or no reading it stops, and nothing goes on again.
- CH3 of the SPD3303X has no current limit (up to 3.2 A). Its step is left out unless you name it: `--only silent_output`.
- Before the service is killed or the cable is pulled it asks whether you are at the OFF key, because MetriDeck cannot switch off then. If switching off takes longer than 10 seconds, it tells you to do it by hand and goes on trying.
- It ends with a Safe State before anything else, also after Ctrl-C, and then asks about each output. If any of that is not clearly fine, the exit code is not 0, and `results.json` says why.

Before you start: close every other program that talks to the instrument, and keep its own OFF key and mains switch in reach. Leave the window open while something is on; Ctrl-C ends the test and switches everything off.

```powershell
python tools/bench_outputs.py rehearse                      # the same steps on a simulated instrument
python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50 --only look
python tools/bench_outputs.py run --model siglent-spd3303x --at 192.168.1.50
```

Start with `--only look`: it sends nothing but questions, also when something goes wrong. The answers, the measured times and every exchange go to `metrideck-bench` in your home folder.

### A real I/O board

The same rule holds as for a real supply or load: only with a person at the board, and with nothing connected to it that could cause harm. An LED with a resistor and a wire are enough. [`tools/io_boards`](tools/io_boards/README.md) has small test programs for an Arduino Mega, an STM32 Nucleo and a Raspberry Pi, a wiring table, and the steps. The results go into the [table in the guide](docs/guides/bench-io.md#checked-on-the-bench). Automated tests never open a real port: they use the simulated board that every description file gives.

After a change under `src/metrideck/auxio`, the list of faults has to pass. It is part of the ordinary suite, and also runs on its own:

```powershell
python -m pytest -n auto tests/auxio/test_fault_list.py
```

## Building release artifacts and verifying clean installs

Build a source distribution (`.tar.gz`) and wheel (`.whl`):

```powershell
python -m pip install build
python -m build --outdir dist
```

Verify the built artifacts in isolated clean virtual environments outside the checkout (both CLI-only and `[gui]` desktop extra, plus sdist-to-wheel rebuild):

```powershell
python tools/verify_release_artifacts.py --dist dist
```

Build and verify the standalone Windows bundle (output in `dist-bundle/`, ignored by git):

```powershell
python tools/build_windows_bundle.py --verify
```

Regenerate the README screenshots and demo walkthrough GIF offscreen from `--demo` mode:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python tools/desk_screenshots.py
python tools/make_demo_gif.py
```

These checks match the automated Windows and Linux CI verification in `.github/workflows/ci.yml` and the release publishing pipeline in `.github/workflows/release.yml`.
