"""The picture of a mask test, as SVG: the band, the waveform over it, and what is outside. No Qt."""
from __future__ import annotations

from html import escape

import numpy as np

from .. import colours
from ..mask import MaskResult
from ..units import format_eng
from . import svg
from .report import time_unit

_PLACES = 1200                      # along the time axis
_MOST_MARKS = 50


def chart(result: MaskResult, *, title: str = "") -> str:
    """For a page. Many samples are drawn as the lowest and highest of each place, so that no glitch gets lost."""
    scale, unit = time_unit(result.stop - result.start)
    starts = np.arange(0, result.samples, max(1, -(-result.samples // _PLACES)))

    def least(values: np.ndarray) -> np.ndarray:
        return np.fmin.reduceat(values, starts)

    def most(values: np.ndarray) -> np.ndarray:
        return np.fmax.reduceat(values, starts)

    x = result.time[starts] * scale
    band = svg.Band(x, least(result.low), most(result.high), colours.trace(2, False))
    low, high = least(result.lowest), most(result.highest)
    line = svg.Line("", np.repeat(x, 2), np.column_stack([low, high]).ravel(), colours.trace(1, False))
    marks = sorted(result.outside, key=lambda part: -part.by)[:_MOST_MARKS]
    at = [int(np.searchsorted(result.time, part.at)) for part in marks if np.isfinite(part.by)]
    above = [result.highest[i] - result.high[i] >= result.low[i] - result.lowest[i] for i in at]
    crosses = svg.Line("", [result.time[i] * scale for i in at], [result.highest[i] if up else result.lowest[i] for i, up in zip(at, above)],
                       "none", bad=frozenset(range(len(at))))
    return svg.chart([line, crosses], title=title or "Mask", x_name=f"Time from the trigger ({unit})", y_name="Waveform and mask",
                     y_unit=result.unit, bands=[band])


def svg_file(result: MaskResult, title: str = "") -> str:
    """As a file of its own, with the verdict above it."""
    head = f"{title}: " if title else ""
    verdict = f"PASS, margin {format_eng(result.margin, result.unit)}" if result.passed and result.margin is not None else \
        f"FAIL, {result.reason.split(': ')[0]}".replace(" us", " µs")       # (not the times: the crosses show them)
    inner = chart(result, title=f"{head}{verdict}").replace("<svg ", f'<svg y="44" width="{svg.WIDTH}" height="{svg.HEIGHT}" ', 1)
    band = f"Mask: ± {format_eng(result.tol_v, result.unit)}, ± {format_eng(result.tol_t, 's')}".replace(" u", " µ")
    if result.parts_outside:
        band += f". Outside: {result.samples_outside} of {result.samples} samples, in {result.parts_outside} part{'s' * (result.parts_outside > 1)}"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg.WIDTH} {svg.HEIGHT + 44}" font-family="sans-serif" '
            f'font-size="12"><rect width="100%" height="100%" fill="white"/><text x="16" y="18" font-size="13" font-weight="bold">'
            f'{escape(head + verdict)}</text><text x="16" y="36">{escape(band)}</text>{inner}</svg>\n')


__all__ = ["chart", "svg_file"]
