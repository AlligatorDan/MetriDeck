"""Transports: the only code that touches USB. Everything above talks to the Transport protocol."""
from __future__ import annotations

import warnings
from typing import Protocol, runtime_checkable

from .errors import DsoError, ScopeNotFound, ScopeTimeout
from .hardware import RESOURCE_MARKER


@runtime_checkable
class Transport(Protocol):
    timeout_ms: int

    def write(self, cmd: str) -> None: ...

    def write_raw(self, data: bytes) -> None: ...

    def read_raw(self) -> bytes: ...

    def query(self, cmd: str) -> str: ...

    def close(self) -> None: ...


_libusb_ready = False


def _prepare_libusb() -> None:
    """pyvisa-py can't find libusb-1.0.dll on Windows; load it once so pyusb caches it."""
    global _libusb_ready
    if _libusb_ready:
        return
    import libusb_package
    import usb.backend.libusb1

    usb.backend.libusb1.get_backend(find_library=libusb_package.find_library)
    _libusb_ready = True


class VisaTransport:
    """USBTMC over pyvisa-py (WinUSB driver)."""

    def __init__(self, resource, timeout_ms: int = 3000):
        self._res = resource
        self.resource_name: str = resource.resource_name
        self.timeout_ms = timeout_ms

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._timeout_ms = int(value)
        self._res.timeout = int(value)

    @staticmethod
    def list_resources() -> list[str]:
        _prepare_libusb()
        import pyvisa

        warnings.filterwarnings("ignore", module="pyvisa_py")
        rm = pyvisa.ResourceManager("@py")
        return [r for r in rm.list_resources() if RESOURCE_MARKER in r]

    @classmethod
    def open(cls, resource: str | None = None, timeout_ms: int = 3000) -> "VisaTransport":
        _prepare_libusb()
        import pyvisa

        warnings.filterwarnings("ignore", module="pyvisa_py")
        rm = pyvisa.ResourceManager("@py")
        if resource is None:
            found = [r for r in rm.list_resources() if RESOURCE_MARKER in r]
            if not found:
                raise ScopeNotFound(
                    "no Hantek DSO2000 scope found on USB (is it plugged in directly, "
                    "and is the WinUSB driver installed with Zadig?)")
            resource = found[0]
        try:
            res = rm.open_resource(resource)
        except Exception as e:  # noqa: BLE001 - pyvisa raises several types here
            raise ScopeNotFound(f"could not open {resource}: {e}") from e
        return cls(res, timeout_ms)

    def _wrap(self, fn, *args):
        import pyvisa

        try:
            return fn(*args)
        except pyvisa.errors.VisaIOError as e:
            if e.error_code == pyvisa.constants.StatusCode.error_timeout:
                self._try_clear()
                raise ScopeTimeout(f"scope did not answer within {self.timeout_ms} ms") from e
            raise DsoError(f"USB I/O error: {e}") from e
        except Exception as e:  # noqa: BLE001 - pyusb errors on unplug
            if isinstance(e, DsoError):
                raise
            raise DsoError(f"USB I/O error: {e}") from e

    def _try_clear(self) -> None:
        try:
            self._res.clear()
        except Exception:  # noqa: BLE001
            pass

    def write(self, cmd: str) -> None:
        self._wrap(self._res.write, cmd)

    def write_raw(self, data: bytes) -> None:
        self._wrap(self._res.write_raw, data)

    def read_raw(self) -> bytes:
        return self._wrap(self._res.read_raw)

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read_raw().decode("ascii", errors="replace").strip()

    def close(self) -> None:
        try:
            self._res.close()
        except Exception:  # noqa: BLE001
            pass
