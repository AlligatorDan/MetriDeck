"""hantek_dso2000.qt_gc is importable without Qt (PySide6 is imported only when it is used)."""
import subprocess
import sys


def test_importing_qt_gc_does_not_import_pyside():
    code = ("import sys; import hantek_dso2000.qt_gc as m; "
            "assert 'PySide6' not in sys.modules; assert callable(m.collect_garbage_on_gui_thread)")
    subprocess.run([sys.executable, "-c", code], check=True)
