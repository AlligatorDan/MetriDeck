"""Line charts as SVG text, for reports that are one file and need no program but a browser. No Qt, no JavaScript."""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html import escape

from .. import colours
from ..quantities import NO_PREFIX_UNITS
from ..units import eng_scale, format_eng

WIDTH, HEIGHT = 760, 280
_LEFT, _RIGHT, _TOP, _BOTTOM = 72, 16, 14, 46
_TICKS = 6
_INK, _GRID, _LIMIT = "#444444", "#dddddd", colours.text("red", False)


@dataclass(frozen=True)
class Line:
    """`points`: a mark at each of them, as of a sweep with few. `bad`: the numbers of those that did not meet their limits."""

    label: str
    x: Sequence[float]
    y: Sequence[float]
    colour: str
    points: bool = False
    bad: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Band:
    """The area between two lines, behind everything else."""

    x: Sequence[float]
    low: Sequence[float]
    high: Sequence[float]
    colour: str


@dataclass(frozen=True)
class _Axis:
    low: float
    high: float
    ticks: tuple[float, ...]
    scale: float                                    # a tick is shown divided by this
    unit: str                                       # with its prefix
    log: bool = False

    def at(self, value: float) -> float:
        """0 at the low end, 1 at the high one."""
        if self.log:
            return (math.log10(value) - math.log10(self.low)) / (math.log10(self.high) - math.log10(self.low))
        return (value - self.low) / (self.high - self.low)

    def shown(self, tick: float) -> str:
        value = tick / self.scale
        if self.log:                                # (10k, and not 1e+04)
            return format_eng(value).replace(" ", "").replace("u", "µ")
        if len(self.ticks) < 2:
            return f"{value:.4g}"
        step = abs(self.ticks[1] - self.ticks[0]) / self.scale
        if step < 1e-6 or abs(value) >= 1e6:
            return f"{value:.6g}"
        text = f"{value:.{max(0, -math.floor(math.log10(step) + 1e-9))}f}"
        return text.lstrip("-") if float(text) == 0 else text


def _scaled(most: float, unit: str) -> tuple[float, str]:
    if not unit or unit in NO_PREFIX_UNITS or unit == "degC":
        return 1.0, unit
    scale, prefix = eng_scale(most)
    return scale, prefix.replace("u", "µ") + unit


def _linear(values: list[float], unit: str, *, room: bool) -> _Axis:
    low, high = min(values), max(values)
    if high - low <= 1e-9 * max(abs(low), abs(high)):       # one value: the line goes through the middle
        half = abs(high) * 0.05 or 1.0
        low, high = low - half, high + half
    elif room:
        low, high = low - (high - low) * 0.06, high + (high - low) * 0.06
    raw = (high - low) / _TICKS
    base = 10.0 ** math.floor(math.log10(raw))
    step = next(m * base for m in (1, 2, 5, 10) if m * base >= raw * (1 - 1e-9))
    first = math.ceil(low / step - 1e-9)
    ticks = tuple(n * step for n in range(first, math.floor(high / step + 1e-9) + 1))
    return _Axis(low, high, ticks, *_scaled(max(abs(low), abs(high)), unit))


def _logarithmic(values: list[float], unit: str) -> _Axis:
    low, high = min(values), max(values)
    low, high = low / (high / low) ** 0.02, high * (high / low) ** 0.02
    decades = range(math.floor(math.log10(low)), math.ceil(math.log10(high)) + 1)
    marks = (1, 2, 5) if high / low < 1000 else (1,)
    ticks = tuple(m * 10.0 ** d for d in decades for m in marks if low <= m * 10.0 ** d <= high)
    return _Axis(low, high, ticks, *_scaled(math.sqrt(low * high), unit), log=True)


def suits_log(values: Iterable[float]) -> bool:
    """Values such as 100 Hz, 1 kHz, 10 kHz: on a linear axis all but the last would be at its left end."""
    numbers = sorted(set(values))
    return len(numbers) > 2 and numbers[0] > 0 and numbers[-1] / numbers[0] >= 50


def _finite(values: Iterable[float]) -> list[float]:
    return [float(v) for v in values if math.isfinite(v)]


def chart(lines: Sequence[Line], *, title: str, x_name: str, y_name: str, x_unit: str = "", y_unit: str = "", log_x: bool = False,
          limits: tuple[float | None, float | None] = (None, None), bands: Sequence[Band] = ()) -> str:
    """The chart, or "" if there is nothing to draw. `limits`: two dashed lines. A value that is not finite is a gap. `title` is
    for those who cannot see it; `x_name` and `y_name` stand at the axes, with the unit."""
    bounds = [v for v in limits if v is not None and math.isfinite(v)]
    xs = [v for line in lines for v in _finite(line.x) if not log_x or v > 0]
    ys = [v for line in lines for v in _finite(line.y)] + [v for band in bands for side in (band.low, band.high) for v in _finite(side)]
    if not xs or not ys:
        return ""
    x_axis = _logarithmic(xs, x_unit) if log_x and max(xs) > min(xs) else _linear(xs, x_unit, room=any(ln.points for ln in lines))
    y_axis = _linear(ys + bounds, y_unit, room=True)
    wide, tall = WIDTH - _LEFT - _RIGHT, HEIGHT - _TOP - _BOTTOM

    def px(value: float) -> float:
        return _LEFT + wide * x_axis.at(value)

    def py(value: float) -> float:
        return _TOP + tall * (1 - y_axis.at(value))

    out = [f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{escape(title)}"><title>{escape(title)}</title>']
    for tick in x_axis.ticks:
        out.append(f'<path d="M{px(tick):.1f} {_TOP}V{_TOP + tall}" stroke="{_GRID}"/>'
                   f'<text x="{px(tick):.1f}" y="{_TOP + tall + 16}" text-anchor="middle">{escape(x_axis.shown(tick))}</text>')
    for tick in y_axis.ticks:
        out.append(f'<path d="M{_LEFT} {py(tick):.1f}H{_LEFT + wide}" stroke="{_GRID}"/>'
                   f'<text x="{_LEFT - 7}" y="{py(tick) + 4:.1f}" text-anchor="end">{escape(y_axis.shown(tick))}</text>')
    out.append(f'<rect x="{_LEFT}" y="{_TOP}" width="{wide}" height="{tall}" fill="none" stroke="{_INK}"/>')
    out.append(f'<text x="{_LEFT + wide / 2:.1f}" y="{HEIGHT - 8}" text-anchor="middle">{escape(_named(x_name, x_axis.unit))}</text>')
    middle = _TOP + tall / 2
    out.append(f'<text x="14" y="{middle:.1f}" text-anchor="middle" transform="rotate(-90 14 {middle:.1f})">'
               f'{escape(_named(y_name, y_axis.unit))}</text>')
    for band in bands:
        edge = [*zip(band.x, band.high), *reversed([*zip(band.x, band.low)])]
        out.append(f'<path d="M{"L".join(f"{px(float(x)):.1f} {py(float(y)):.1f}" for x, y in edge)}Z" fill="{band.colour}" '
                   f'fill-opacity="0.3"/>')
    for bound in bounds:
        out.append(f'<path d="M{_LEFT} {py(bound):.1f}H{_LEFT + wide}" stroke="{_LIMIT}" stroke-dasharray="6 4"/>')
    for line in lines:
        out.append(_drawn(line, px, py, positive=x_axis.log))
    return "".join(out) + "</svg>"


def _named(name: str, unit: str) -> str:
    return f"{name} ({unit})" if unit else name


def _drawn(line: Line, px, py, *, positive: bool) -> str:
    path, marks, pen_down = [], [], False
    for number, (x, y) in enumerate(zip(line.x, line.y)):
        if not (math.isfinite(x) and math.isfinite(y)) or positive and x <= 0:
            pen_down = False
            continue
        at_x, at_y = px(float(x)), py(float(y))
        path.append(f"{'L' if pen_down else 'M'}{at_x:.1f} {at_y:.1f}")
        pen_down = True
        if number in line.bad:                      # (a cross, not only another colour)
            marks.append(f'<path d="M{at_x - 5:.1f} {at_y - 5:.1f}l10 10m0 -10l-10 10" stroke="{_LIMIT}" stroke-width="2.5"/>')
        elif line.points:
            marks.append(f'<circle cx="{at_x:.1f}" cy="{at_y:.1f}" r="3" fill="{line.colour}"/>')
    return (f'<path d="{"".join(path)}" fill="none" stroke="{line.colour}" stroke-width="1.3" stroke-linejoin="round"/>'
            + "".join(marks))


__all__ = ["Band", "Line", "chart", "suits_log"]
