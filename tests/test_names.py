"""What a program is called when it does not say so itself."""
from __future__ import annotations

import sys

import pytest

from metrideck.names import program_name


@pytest.mark.parametrize("argv0, worker, name", [
    (r"C:\bench\ripple_test.py", False, "ripple_test.py"), ("/home/me/soak.py", False, "soak.py"),
    ("/venv/bin/pytest", False, "pytest"), (r"C:\venv\Scripts\pytest.exe", False, "pytest"),
    (r"C:\py\Lib\site-packages\pytest\__main__.py", False, "pytest"),
    ("-c", True, "pytest"), (r"C:\bench\ripple_test.py", True, "ripple_test.py"),
    ("/x/ipykernel_launcher.py", False, "Jupyter"), ("", False, "python"), ("-c", False, "python"),
    ("-m", False, "python"), ("__main__.py", False, "python"), ("-", False, "python"), (".", False, "python"),
    ("/", False, "python"), ("C:\\", False, "python"), ("..", False, "python")])
def test_a_program_is_called_by_its_file(monkeypatch, argv0, worker, name):
    monkeypatch.setattr(sys, "argv", [argv0])
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0") if worker else monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert program_name() == name


def test_a_program_without_arguments_has_a_name_too(monkeypatch):
    """Python inside another program."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(sys, "argv", [])
    assert program_name() == "python"
    monkeypatch.delattr(sys, "argv")
    assert program_name() == "python"
