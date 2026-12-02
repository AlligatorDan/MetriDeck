"""No test here may see the owner's instrument registry, service or desk config: `LogDefinition`
validation reads the registry, and the desk config names the default log folder. Pointing
`FREESCOPE_DESK_CONFIG` at a file that does not exist is not enough on its own: `DeskConfig.load()`
then falls back to the defaults, which are the owner's real `Documents\\FreeScope` folders - exactly
where a log written without `--out` would land. So the Documents folder is redirected too, as the
desk tests do.

And no test here may reach the bench either. These tests fake the service path, but a command line
that asks for a direct connection - or a regression that re-adds one - would otherwise go looking at
real USB and open a real COM port, which is what happened once while a red test was being read. So
the two low-level openers are refused for the whole subtree. The fakes never use them: the service
hands out `FakeTransport`, `service.test_slots.Bench` gives `SerialLink` its own `open_port`, and
`--fake` builds simulated transports of its own."""
from __future__ import annotations

import importlib

import pytest


@pytest.fixture(autouse=True)
def no_user_registry_or_service(tmp_path_factory, monkeypatch):
    empty = tmp_path_factory.mktemp("freescope-user")
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(empty / "instruments.json"))
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(empty))
    monkeypatch.setenv("FREESCOPE_DESK_CONFIG", str(empty / "freescope.json"))
    from freescope.desk import config

    monkeypatch.setattr(config, "documents_dir", lambda: empty / "Documents")


@pytest.fixture(autouse=True)
def no_real_instruments(monkeypatch):
    """USB and the serial ports are unreachable from this subtree: whatever asks for them is a bug, and
    it says so here rather than going to the bench. A package that is not installed needs no guard -
    the code that would have used it cannot reach hardware either."""

    def refuse(what: str):
        def opener(*args, **kwargs):
            raise AssertionError(f"a datalog test tried to reach real hardware: {what}")
        opener.refuses_hardware = what                      # so a test can see the guard is in place
        return opener

    # `pyvisa` is a dependency of the package itself; `serial` is the optional `fluke` extra, and where it
    # is not installed the code that would have used it cannot reach a port either, so there is nothing to
    # guard. Both openers are imported inside the functions that call them, so the module attribute it is.
    for module_name, attribute, what in (
            ("pyvisa", "ResourceManager", "pyvisa: a USB/VISA scan or open"),   # transport.VisaTransport
            ("serial", "Serial", "pyserial: a COM port")):                       # fluke.link._open_serial
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        monkeypatch.setattr(module, attribute, refuse(what))
