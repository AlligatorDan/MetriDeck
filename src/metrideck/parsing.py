"""Reply parsing and value formatting shared by the Scope groups."""
from __future__ import annotations

import math
from typing import Callable

from . import hardware as hw
from .errors import ProtocolError


def _to_bool(reply: str) -> bool:
    r = reply.strip().upper()
    if r in ("1", "ON"):
        return True
    if r in ("0", "OFF"):
        return False
    raise ProtocolError(f"expected a boolean reply, got {reply!r}")


def _to_float(reply: str) -> float:
    try:
        return float(reply.strip().split()[-1])
    except (ValueError, IndexError) as e:
        raise ProtocolError(f"expected a number, got {reply!r}") from e


def _close(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        return math.isclose(float(a), float(b), rel_tol=0.01, abs_tol=1e-12)
    return a == b


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "ON" if v else "OFF"
    if isinstance(v, float):
        return f"{v:.9g}"
    return str(v)


def _source_token(source: int) -> str:
    if source not in hw.CHANNELS:
        raise ValueError(f"trigger source must be 1 or 2, got {source!r}")
    return f"CHANnel{source}"


def _parse_source(reply: str) -> int:
    r = reply.strip().upper()
    if r.endswith("1"):
        return 1
    if r.endswith("2"):
        return 2
    raise ProtocolError(f"unexpected trigger source {reply!r}")


def _friendly(table: dict[str, str]) -> Callable[[str], str]:
    rev = {v.upper(): k for k, v in table.items()}

    def parse(reply: str) -> str:
        r = reply.strip().upper()
        for token, friendly in rev.items():
            if r in (token, token[:4]):
                return friendly
        raise ProtocolError(f"unexpected reply {reply!r}")
    return parse
