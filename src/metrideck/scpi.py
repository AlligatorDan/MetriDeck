"""SCPI header normalisation shared by the fake scope and the Scope journal."""
from __future__ import annotations

import re

_LONG = {
    "CHANNEL": "CHAN", "DISPLAY": "DISP", "SCALE": "SCAL", "OFFSET": "OFFS", "COUPLING": "COUP",
    "PROBE": "PROB", "TIMEBASE": "TIM", "POSITION": "POS", "TRIGGER": "TRIG", "SWEEP": "SWE",
    "EDGE": "EDG", "SOURCE": "SOUR", "LEVEL": "LEV", "SLOPE": "SLOP", "STATUS": "STAT",
    "MEASURE": "MEAS", "ENABLE": "ENAB", "ITEM": "ITEM", "SWITCH": "SWIT", "TYPE": "TYPE",
    "FREQ": "FREQ", "AMP": "AMP", "DUTY": "DUTY", "RUNNING": "RUNN", "ACQUIRE": "ACQ",
    "POINTS": "POIN", "SRATE": "SRAT", "FORCE": "FORC", "PRIVATE": "PRIV", "WAVEFORM": "WAV",
    "DATA": "DATA", "ALL": "ALL", "MODE": "MODE", "DDS": "DDS",
}
_NODE = re.compile(r"^([A-Za-z*_]+)(\d*)$")


def _table_nodes() -> dict[str, str]:
    """Long and short forms of every node in the settings table -> one canonical (long, upper-case) name,
    so ':TRIG:PULS:WID' and ':TRIGger:PULSe:WIDth' canonicalise alike. Round-1 names in _LONG win."""
    from .features import FEATURES

    known = set(_LONG) | set(_LONG.values())
    out: dict[str, str] = {}
    for row in FEATURES.values():
        for node in row.header.lstrip(":").split(":"):
            m = _NODE.match(node)
            name = m.group(1)
            long = name.upper()
            if long in known:
                continue
            short = "".join(c for c in name if not c.islower()).upper()
            out.setdefault(long, long)
            if short not in known:
                out.setdefault(short, long)
    return out


_EXTRA = _table_nodes()


def canon(header: str) -> str:
    """':CHANnel1:SCALe' / ':CHAN1:SCAL' / ':channel1:scale' -> 'CHAN1:SCAL'."""
    out = []
    for node in header.strip().lstrip(":").split(":"):
        m = _NODE.match(node.strip())
        if not m:
            return "?" + header
        name = m.group(1).upper()
        out.append(_LONG.get(name, _EXTRA.get(name, name)) + m.group(2))
    return ":".join(out)
