## Quick Install (Recommended for Python / Technical Users)

Try the built-in `--demo` simulator in under 30 seconds with zero manual venv setup:

```bash
uvx --from "metrideck[gui]" metrideck --demo
```

Or using `pipx`:

```bash
pipx run --spec "metrideck[gui]" metrideck --demo
# Persistent install:
pipx install "metrideck[gui]"
```

Headless CLI / CI / `pytest` installation (no Qt/PySide6):

```bash
pip install metrideck
```

## Standalone Windows Bundle (No Python Required)

Download `MetriDeck-*-win64.zip`, extract it, and run `MetriDeck.exe` (or launch with `--demo` to try the simulated bench immediately).

> **Windows SmartScreen Notice:** The standalone Windows bundle is currently unsigned. On first launch, Windows SmartScreen may show *"Windows protected your PC"* — click **More info** -> **Run anyway** if you trust this release and verified its hash in `SHA256SUMS.txt`.
