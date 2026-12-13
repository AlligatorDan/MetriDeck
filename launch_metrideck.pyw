"""Double-click to start the scope service and open MetriDeck (pythonw: no console window)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))     # works without the package installed too

from metrideck.desk.launch import main_entry  # noqa: E402

main_entry()
