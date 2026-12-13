# Contributing to MetriDeck

**MetriDeck** is an open-source Python bench automation suite for electronics test instrumentation (oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instruments, and bench fixtures). Thanks for your interest in contributing. User-facing installation from release artifacts lives in [README.md](README.md); this guide covers local development checkouts, tests and packaging.

## Development setup (editable install)

Use Windows 11 (x64) and Python 3.10 to match the tested development setup. From a clone of the repository (`https://github.com/AlligatorDan/MetriDeck`):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[plot,gui,dev]"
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
python -m pytest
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

This is the same verification run by `.github/workflows/windows-release.yml` on GitHub Actions.
