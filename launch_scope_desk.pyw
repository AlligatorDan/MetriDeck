"""Double-click to start the scope service and open Scope Desk (pythonw: no console window)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))     # works without the package installed too

from hantek_dso2000.desk.launch import main_entry  # noqa: E402

main_entry()
