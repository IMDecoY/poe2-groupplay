"""Server-rendered SVG charts — pure stdlib, no network, no JS."""

from __future__ import annotations

import html
import logging
from math import ceil, floor, log10
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)

PALETTE = ["#c8a35a", "#4fb3a9", "#9b7bd8", "#e07a5f", "#5b9bd5", "#8fbf5a"]
TEXT_COLOR = "#e6e0d3"
GRID_COLOR = "#3a3833"

_MARGIN_LEFT = 52.0
_MARGIN_RIGHT = 16.0
_MARGIN_TOP = 36.0
_MARGIN_BOTTOM = 56.0
_TITLE_HEIGHT = 24.0
_MAX_LABEL = 18
_ROTATE_THRESHOLD = 6


def _fmt(v: float) -> str:
    """Format a value for display: 2 decimals, trimmed of trailing zeros."""
    s = f"{v:.2f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _truncate(label: str) -> str:
    if len(label) > _MAX_LABEL:
        return label[: _MAX_LABEL - 1] + "…"
    return label


def _color(i: int) -> str:
    return PALETTE[i % len(PALETTE)]


def nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    """Return tick values on 1/2/5×10^k steps covering [lo, hi].

    Always includes at least one tick <= lo and one tick >= hi.
    lo == hi is widened by ±1 first.
    """
    if n < 1:
        n = 1
    if lo == hi:
        lo -= 1.0
        hi += 1.0
    if lo > hi:
        lo, hi = hi, lo
    span = hi - lo
    if span <= 0:
        span = 1.0
    raw_step = span / n
    if raw_step <= 0:
        raw_step = 1.0
    mag = 10 ** floor(log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.0:
        step = mag
    elif norm <= 2.0:
        step = 2.0 * mag
    else:
        step = 5.0 * mag
    first = floor(lo / step) * step
    last = ceil(hi / step) * step
    ticks: list[float] = []
    k = first
    guard = 0
    while k <= last + step * 1e-9 and guard < 1000:
        ticks.append(round(k, 10))
        k += step
        guard += 1
    if not ticks or ticks[0] > lo:
        ticks.insert(0, round(floor(lo / step) * step, 10))
    if not ticks or ticks[-1] < hi:
        ticks.append(round(ceil(hi / step) * step, 10))
    return ticks


def _svg_open(title: str, width: int, height: int) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title, quote=True)}">'
        f"<title>{escape(title)}</title>"
    )


def _empty_svg(title: str, width: int, height: int) -> str:
    cx, cy = width / 2, height / 2
    body = (
        f'<text x="{cx}" y="{cy}" fill="{TEXT_COLOR}" '
        f'font-family="sans-serif" font-size="14" text-anchor="middle">'
        f"No data yet</text>"
    )
    return f"{_svg_open(title, width, height)}{body}</svg>"


def _y_scale(ticks: list[float], plot_top: float, plot_bottom: float) -> tuple[float, float]:
    lo, hi = min(ticks), max(ticks)
    if hi == lo:
        hi = lo + 1.0
    span = hi - lo
    scale = (plot_bottom - plot_top) / span
    return scale, lo


def _y_pos(v: float, scale: float, lo: float, plot_bottom: float) -> float:
    return plot_bottom - (v - lo) * scale


def _axis_and_grid(
    ticks: list[float], scale: float, lo: float, plot_top: float, plot_bottom: float
) -> str:
    parts: list[str] = []
    for t in ticks:
        y = _y_pos(t, scale, lo, plot_bottom)
        parts.append(
            f'<line x1="0" y1="{y:.1f}" x2="100%" y2="{y:.1f}" '
            f'stroke="{GRID_COLOR}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="-6" y="{y + 4:.1f}" fill="{TEXT_COLOR}" '
            f'font-family="sans-serif" font-size="10" text-anchor="end">'
            f"{escape(_fmt(t))}</text>"
        )
    return "".join(parts)


def bar_chart(
    items: list[tuple[str, float]],
    *,
    title: str,
    y_label: str,
    width: int = 640,
    height: int = 260,
) -> str:
    if not items:
        return _empty_svg(title, width, height)
    plot_left = _MARGIN_LEFT
    plot_right = width - _MARGIN_RIGHT
    plot_top = _MARGIN_TOP + _TITLE_HEIGHT
    plot_bottom = height - _MARGIN_BOTTOM
    ticks = nice_ticks(min(0.0, min(v for _, v in items)), max(0.0, max(v for _, v in items)))
    scale, lo = _y_scale(ticks, plot_top, plot_bottom)
    n = len(items)
    slot = (plot_right - plot_left) / n
    bar_w = slot * 0.6
    rotate = n > _ROTATE_THRESHOLD

    body: list[str] = []
    grid = _axis_and_grid(ticks, scale, lo, plot_top, plot_bottom)
    body.append(f'<g transform="translate({plot_left},0)">{grid}</g>')

    for i, (label, value) in enumerate(items):
        color = _color(i)
        x = plot_left + slot * i + (slot - bar_w) / 2
        y0 = _y_pos(lo, scale, lo, plot_bottom)
        y1 = _y_pos(value, scale, lo, plot_bottom)
        top = min(y0, y1)
        h = abs(y1 - y0)
        body.append(
            f'<rect x="{x:.1f}" y="{top:.1f}" width="{bar_w:.1f}" height="{h:.1f}" '
            f'fill="{color}"><title>{escape(label)}: {escape(_fmt(value))}</title></rect>'
        )
        body.append(
            f'<text x="{x + bar_w / 2:.1f}" y="{top - 4:.1f}" fill="{TEXT_COLOR}" '
            f'font-family="sans-serif" font-size="10" text-anchor="middle">'
            f"{escape(_fmt(value))}</text>"
        )
        lx = plot_left + slot * i + slot / 2
        ly = plot_bottom + 14
        shown = escape(_truncate(label))
        if rotate:
            body.append(
                f'<text x="{lx:.1f}" y="{ly:.1f}" fill="{TEXT_COLOR}" '
                f'font-family="sans-serif" font-size="10" text-anchor="end" '
                f'transform="rotate(-30 {lx:.1f} {ly:.1f})">{shown}</text>'
            )
        else:
            body.append(
                f'<text x="{lx:.1f}" y="{ly:.1f}" fill="{TEXT_COLOR}" '
                f'font-family="sans-serif" font-size="10" text-anchor="middle">'
                f"{shown}</text>"
            )

    body.append(
        f'<text x="12" y="{(plot_top + plot_bottom) / 2:.1f}" fill="{TEXT_COLOR}" '
        f'font-family="sans-serif" font-size="11" text-anchor="middle" '
        f'transform="rotate(-90 12 {(plot_top + plot_bottom) / 2:.1f})">'
        f"{escape(y_label)}</text>"
    )
    return f"{_svg_open(title, width, height)}{''.join(body)}</svg>"


def line_chart(
    series: list[tuple[str, list[tuple[str, float]]]],
    *,
    title: str,
    y_label: str,
    width: int = 640,
    height: int = 260,
) -> str:
    if not series or all(not pts for _, pts in series):
        return _empty_svg(title, width, height)

    # Shared x categories in first-seen order across all series.
    categories: list[str] = []
    seen: set[str] = set()
    for _, pts in series:
        for x, _ in pts:
            if x not in seen:
                seen.add(x)
                categories.append(x)
    if not categories:
        return _empty_svg(title, width, height)

    plot_left = _MARGIN_LEFT
    plot_right = width - _MARGIN_RIGHT
    plot_top = _MARGIN_TOP + _TITLE_HEIGHT
    plot_bottom = height - _MARGIN_BOTTOM

    all_vals = [v for _, pts in series for _, v in pts]
    ticks = nice_ticks(min(0.0, min(all_vals)), max(0.0, max(all_vals)))
    scale, lo = _y_scale(ticks, plot_top, plot_bottom)

    nc = len(categories)
    span_x = plot_right - plot_left
    step_x = span_x / nc if nc > 1 else 0.0

    def x_pos(i: int) -> float:
        if nc == 1:
            return plot_left + span_x / 2
        return plot_left + step_x * i + step_x / 2

    body: list[str] = []
    grid = _axis_and_grid(ticks, scale, lo, plot_top, plot_bottom)
    body.append(f'<g transform="translate({plot_left},0)">{grid}</g>')

    # x category labels
    for i, cat in enumerate(categories):
        lx = x_pos(i)
        shown = escape(_truncate(cat))
        if nc > _ROTATE_THRESHOLD:
            body.append(
                f'<text x="{lx:.1f}" y="{plot_bottom + 14:.1f}" fill="{TEXT_COLOR}" '
                f'font-family="sans-serif" font-size="10" text-anchor="end" '
                f'transform="rotate(-30 {lx:.1f} {plot_bottom + 14:.1f})">{shown}</text>'
            )
        else:
            body.append(
                f'<text x="{lx:.1f}" y="{plot_bottom + 14:.1f}" fill="{TEXT_COLOR}" '
                f'font-family="sans-serif" font-size="10" text-anchor="middle">'
                f"{shown}</text>"
            )

    for si, (name, pts) in enumerate(series):
        color = _color(si)
        by_cat = {c: v for c, v in pts}
        points: list[str] = []
        for i, cat in enumerate(categories):
            if cat not in by_cat:
                continue
            px = x_pos(i)
            py = _y_pos(by_cat[cat], scale, lo, plot_bottom)
            points.append(f"{px:.1f},{py:.1f}")
        if len(points) > 1:
            body.append(
                f'<polyline points="{" ".join(points)}" fill="none" '
                f'stroke="{color}" stroke-width="2" />'
            )
        for i, cat in enumerate(categories):
            if cat not in by_cat:
                continue
            px = x_pos(i)
            py = _y_pos(by_cat[cat], scale, lo, plot_bottom)
            body.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3" fill="{color}">'
                f"<title>{escape(name)} — {escape(cat)}: {escape(_fmt(by_cat[cat]))}</title>"
                f"</circle>"
            )

    # y label
    mid_y = (plot_top + plot_bottom) / 2
    body.append(
        f'<text x="12" y="{mid_y:.1f}" fill="{TEXT_COLOR}" '
        f'font-family="sans-serif" font-size="11" text-anchor="middle" '
        f'transform="rotate(-90 12 {mid_y:.1f})">{escape(y_label)}</text>'
    )

    # legend top-right when >1 series
    if len(series) > 1:
        legend_x = plot_right - 8
        for si, (name, _) in enumerate(series):
            ly = plot_top + 4 + si * 16
            body.append(
                f'<rect x="{legend_x - 90:.1f}" y="{ly - 8:.1f}" width="12" height="12" '
                f'fill="{_color(si)}" />'
            )
            body.append(
                f'<text x="{legend_x - 74:.1f}" y="{ly + 2:.1f}" fill="{TEXT_COLOR}" '
                f'font-family="sans-serif" font-size="10" text-anchor="start">'
                f"{escape(_truncate(name))}</text>"
            )

    return f"{_svg_open(title, width, height)}{''.join(body)}</svg>"
