"""Tests for poe2gp.charts — pure stdlib SVG generation."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from poe2gp.charts import bar_chart, line_chart, nice_ticks

SVG_NS = "http://www.w3.org/2000/svg"


def _parse(svg: str) -> ET.Element:
    return ET.fromstring(svg)


def _find_all(el: ET.Element, tag: str) -> list[ET.Element]:
    return el.findall(f".//{{{SVG_NS}}}{tag}")


def test_svg_parses_and_has_title_and_ylab() -> None:
    svg = bar_chart([("a", 1.0), ("b", 2.0)], title="My Chart", y_label="Count")
    root = _parse(svg)
    assert root.tag == f"{{{SVG_NS}}}svg"
    assert root.get("role") == "img"
    assert root.get("aria-label") == "My Chart"
    assert root.get("viewBox").startswith("0 0 640 260")
    title_el = root.find(f"{{{SVG_NS}}}title")
    assert title_el is not None
    assert title_el.text == "My Chart"
    # y label present as escaped text somewhere
    assert "Count" in svg


def test_bar_escaping() -> None:
    svg = bar_chart([("<b>&", 3.0)], title="Esc", y_label="V")
    root = _parse(svg)  # must still parse
    assert root is not None
    rects = _find_all(root, "rect")
    assert rects
    titles = [t.text for t in root.iter(f"{{{SVG_NS}}}title")]
    assert any(t is not None and t.startswith("<b>&:") for t in titles)
    # raw ampersand/lt should be escaped in the markup
    assert "&lt;b&gt;&amp;" in svg


def test_nice_ticks_basic() -> None:
    ticks = nice_ticks(0, 10)
    assert ticks[0] <= 0
    assert ticks[-1] >= 10
    assert all(ticks[i] < ticks[i + 1] for i in range(len(ticks) - 1))


def test_nice_ticks_steps_are_125() -> None:
    for lo, hi in [(0, 3), (0, 7), (0, 70), (0, 700)]:
        ticks = nice_ticks(lo, hi)
        diffs = [round(ticks[i + 1] - ticks[i], 6) for i in range(len(ticks) - 1)]
        assert len(set(diffs)) == 1  # uniform step
        step = diffs[0]
        # step should be 1,2,5 x 10^k
        import math

        mag = 10 ** math.floor(math.log10(step))
        assert abs(step / mag - round(step / mag)) < 1e-6
        assert round(step / mag) in (1, 2, 5)


def test_nice_ticks_equal_widens() -> None:
    ticks = nice_ticks(5.0, 5.0)
    assert ticks[0] <= 5.0
    assert ticks[-1] >= 5.0
    assert ticks[0] < ticks[-1]


def test_nice_ticks_covers_negatives() -> None:
    ticks = nice_ticks(-5, 5)
    assert ticks[0] <= -5
    assert ticks[-1] >= 5


def test_empty() -> None:
    for svg in (
        bar_chart([], title="Empty", y_label="V"),
        line_chart([], title="Empty", y_label="V"),
    ):
        root = _parse(svg)
        texts = [t.text for t in root.iter(f"{{{SVG_NS}}}text")]
        assert "No data yet" in texts


def test_line_legend_multi_series() -> None:
    series = [
        ("Alpha", [("d1", 1.0), ("d2", 2.0)]),
        ("Beta", [("d1", 3.0), ("d2", 4.0)]),
    ]
    svg = line_chart(series, title="Trend", y_label="Val")
    root = _parse(svg)
    polylines = _find_all(root, "polyline")
    assert len(polylines) == 2
    # legend shows both series names
    assert "Alpha" in svg and "Beta" in svg
    # no legend for single series
    single = line_chart([series[0]], title="Trend", y_label="Val")
    assert "Beta" not in single


def test_many_bars_rotated() -> None:
    items = [(f"cat{i}", float(i)) for i in range(8)]
    svg = bar_chart(items, title="Many", y_label="V")
    assert "rotate(-30" in svg
    # long labels truncated with ellipsis
    long_items = [("a" * 40, 1.0), ("b" * 40, 2.0)]
    svg2 = bar_chart(long_items, title="Long", y_label="V")
    assert "…" in svg2


def test_bar_value_label_and_title() -> None:
    svg = bar_chart([("x", 2.5)], title="V", y_label="V")
    root = _parse(svg)
    texts = [t.text for t in root.iter(f"{{{SVG_NS}}}text")]
    assert "2.5" in texts
    titles = [t.text for t in root.iter(f"{{{SVG_NS}}}title")]
    assert any(t == "x: 2.5" for t in titles)


def test_title_quotes_escaped_in_aria_label() -> None:
    svg = bar_chart([("a", 1.0)], title='Say "hi" <b>', y_label="y")
    root = _parse(svg)  # would raise on a broken attribute
    assert root.get("aria-label") == 'Say "hi" <b>'
    assert 'aria-label="Say &quot;hi&quot;' in svg
