"""SCPI oscilloscopes that need no driver: Siglent HD and Rigol DHO over LAN, and Hantek 2xx2 handhelds with the open
firmware hantek2xx2-fw on a USB serial port."""
from __future__ import annotations

import re
from typing import Any

from ...errors import DsoError
from ..models import ModelDescription
from .base import ScpiScopeBase, open_direct_link
from .hantek_2xx2 import FakeHantek2xx2, Hantek2xx2
from .rigol_dho import FakeRigolDHO, RigolDHO, RigolPreamble, decode_rigol_samples, parse_rigol_preamble
from .siglent_hd import FakeSiglentHD, SiglentHD, WaveDesc, decode_siglent_samples, pack_wavedesc, parse_wavedesc

_SCOPE_METRICS = ("vpp", "vrms", "vavg", "vmax", "vmin", "freq", "period", "duty", "rise", "fall")


def _scope_readings(n_channels: int) -> tuple[str, ...]:
    return tuple(f"ch{ch}.{m}" for ch in range(1, n_channels + 1) for m in _SCOPE_METRICS)


def _open_scope_slot_link(config: Any, *, default_port: int, idn_match: str, display_name: str, connection: str):
    """Open the direct link to a SCPI scope inside `InstrumentSlot`."""
    endpoint = getattr(config, "address", None) or getattr(config, "port", None)
    raw_opts = getattr(config, "options_dict", None)
    opts = dict(raw_opts if raw_opts is not None else (getattr(config, "options", None) or {}))
    timeout_ms = int(opts.get("timeout_ms", 5000))
    tr: Any = open_direct_link(endpoint or "", default_port=default_port, timeout_ms=timeout_ms, options=opts,
                               connection=connection, query_idn=True)
    if idn_match and not opts.get("skip_idn_check", False):
        idn = str(getattr(tr, "identity", "") or "")
        if not re.search(idn_match, idn):
            tr.close()
            raise DsoError(f"instrument identity {idn!r} on {endpoint} does not match {display_name} (expected /{idn_match}/)")
    return tr


def scpi_scope_registrations():
    """Build `DriverRegistration` entries for the SCPI scopes."""
    from ...drivers.loader import DriverRegistration

    specs = (
        ("siglent-sds800x-hd", "Siglent SDS804X HD", SiglentHD, 4, 5025, SiglentHD.idn_match),
        ("siglent-sds802x-hd", "Siglent SDS802X HD", SiglentHD, 2, 5025, SiglentHD.idn_match),
        ("rigol-dho800", "Rigol DHO804 / DHO900", RigolDHO, 4, 5555, RigolDHO.idn_match),
        ("rigol-dho802", "Rigol DHO802", RigolDHO, 2, 5555, RigolDHO.idn_match),
        (Hantek2xx2.model_id, Hantek2xx2.display_name, Hantek2xx2, 2, None, Hantek2xx2.idn_match),
    )
    regs: list[DriverRegistration] = []
    for ident, name, cls, n_ch, port, idn_re in specs:
        has_meter = cls is Hantek2xx2
        desc = ModelDescription(
            id=ident,
            display_name=name,
            connection=cls.connection,
            channels=tuple(f"CH{i}" for i in range(1, n_ch + 1)),
            captures=frozenset({"normal"}),
            readings=(*(cls.reading_fields if has_meter else ()), *_scope_readings(n_ch)),
            actions=frozenset({"capture", "measure", "log"}),
            has_generator=False,
            decodable_setup=False,
            addable=True,
            tested_firmware=None,  # protocol-compatible (untested on live hardware)
            capabilities=frozenset({"waveform_source", "scalar_meter"} if has_meter else {"waveform_source"}),
        )

        def _make_open(c=cls, n=n_ch, mid=ident, dname=name):
            def _open_driver(
                endpoint: str | None = None,
                *,
                fake: bool = False,
                timeout_ms: int = 5000,
                options: dict[str, Any] | None = None,
                instrument_id: str | None = None,
            ):
                return c.open(
                    endpoint,
                    channel_count=n,
                    model_id=mid,
                    display_name=dname,
                    fake=fake,
                    timeout_ms=timeout_ms,
                    options=options,
                    instrument_id=instrument_id,
                )

            return _open_driver

        regs.append(
            DriverRegistration(
                model=desc,
                open_link=lambda cfg, p=port, pat=idn_re, dname=name, conn=cls.connection: _open_scope_slot_link(
                    cfg, default_port=p or 5025, idn_match=pat, display_name=dname, connection=conn
                ),
                open_driver=_make_open(),
                fake_factory=lambda c=cls, n=n_ch, mid=ident, dname=name: c.open(
                    fake=True, channel_count=n, model_id=mid, display_name=dname
                ),
                profile=None,
                source="builtin-scpi-scope",
                default_port=port,
            )
        )
    return regs


def scope_class(model_id: str) -> type[ScpiScopeBase]:
    """The driver of a model, for what can be known without the scope: its steps, depths and probes."""
    return RigolDHO if model_id.startswith("rigol-") else Hantek2xx2 if model_id == Hantek2xx2.model_id else SiglentHD


__all__ = [
    "FakeHantek2xx2",
    "FakeRigolDHO",
    "FakeSiglentHD",
    "Hantek2xx2",
    "RigolDHO",
    "RigolPreamble",
    "ScpiScopeBase",
    "SiglentHD",
    "WaveDesc",
    "decode_rigol_samples",
    "decode_siglent_samples",
    "pack_wavedesc",
    "parse_rigol_preamble",
    "parse_wavedesc",
    "scope_class",
    "scpi_scope_registrations",
]
