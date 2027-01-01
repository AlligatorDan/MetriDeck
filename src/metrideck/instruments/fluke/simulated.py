"""A simulated meter of any model, for `--fake` programs that name the model."""
from __future__ import annotations

from . import sim123, sim190, sim199c
from .f123 import Fluke123
from .profiles import PROFILES


def simulated_meter(model_id: str) -> Fluke123:
    """`Fluke123` is the entry point of the meter layer: what the meter is, its link's profile says."""
    if model_id not in PROFILES:
        raise ValueError(f"no Fluke is simulated as {model_id!r}")
    if model_id in ("fluke190", "fluke190-2ch"):
        return Fluke123(sim190.fake_link(model=model_id))
    if model_id.startswith("fluke1") and model_id.endswith("c") or model_id.startswith("fluke2"):
        return Fluke123(sim199c.fake_link())
    return Fluke123(sim123.fake_link())
