# Contributing to MetriDeck

**MetriDeck** is an open-source Python bench automation suite for electronics test instrumentation (oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instruments, and bench fixtures). Thanks for your interest in contributing. User-facing installation from release artifacts lives in [README.md](README.md); this guide covers local development checkouts, tests and packaging.

## Development setup (editable install)

MetriDeck targets Python 3.10+ on Windows 11 (x64) and Linux (automated `--fake` CI runs across both Windows and Linux runners). From a clone of the repository (`https://github.com/AlligatorDan/MetriDeck`):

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

After a change of the output engine (`src/metrideck/outputs`), run its whole [fault model](docs/design/output-safety-plan.md#fault-model-what-the-rules-hold-against) as well; the suite above does a tenth of it. It takes from a minute (24 cores) to ten:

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
