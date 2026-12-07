"""Inline SVG drawings of the ordered chart variants of ``FinalReport`` 1.3.2 (``columns``, ``line``, ``waterfall``).

Pure and deterministic: points in, one ``<svg>`` string out; no theme registry, no evidence, no scripts, no CSS
classes (colours and the font are presentation ATTRIBUTES, so the drawing looks the same in a browser and in
WeasyPrint's SVG engine). Every text is escaped. The caller decides what each point says (``display``: usually the
compacted figure) and the exact figure each mark carries in its ``<title>``.

Geometry is in viewBox units: ``width`` 640 for a main column, narrower for a side rail, so the text keeps a readable
size once the drawing is scaled to its box. Nothing is computed from the data beyond the drawing itself: a waterfall's
levels are the running sum its validation already proved consistent.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Iterable, Sequence

MAIN_WIDTH = 640
RAIL_WIDTH = 380
_PLOT_HEIGHT = 170
_TOP = 26               # room for the value labels above the highest mark
_SIDE = 8
_LABEL_FONT = 11
_LINE_GAP = 13
_MAX_LABEL_LINES = 3


@dataclass(frozen=True)
class ChartPalette:
    ink: str
    muted: str
    grid: str
    surface: str
    primary: str
    primary_soft: str
    positive: str
    negative: str
    font: str

    @classmethod
    def from_theme(cls, theme) -> "ChartPalette":
        # WeasyPrint's SVG engine reads a font list only when its names are UNQUOTED (a quoted one falls back to its
        # default face); browsers accept unquoted multi-word names too, so the same attribute works in both.
        font = ", ".join(name.strip().strip("'\"") for name in theme.font_body.split(","))
        return cls(ink=theme.ink, muted=theme.muted, grid=theme.border, surface=theme.surface, primary=theme.primary,
                   primary_soft=theme.primary_soft, positive=theme.success, negative=theme.danger, font=font)


@dataclass(frozen=True)
class Point:
    label: str          # the category (a month, a P&L line)
    value: float
    display: str        # what is written on the mark
    exact: str          # the exact figure, in the mark's <title>


def _e(text: str) -> str:
    return html.escape(str(text), quote=True)


def _n(value: float) -> str:
    return f"{value:.1f}"


def _wrap(label: str, chars: int, longest: int) -> list[str]:
    """Up to three lines cut at spaces: words are joined up to ``chars`` characters, a single word may take up to
    ``longest`` (narrow glyphs) before it is cut; past three lines the last one ends in an ellipsis."""
    words, lines, current = label.split(), [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        # A short connector ("/", "y", "de") stays with the previous word instead of opening a line of its own.
        if len(candidate) <= chars or not current or (len(word) <= 2 and len(candidate) <= longest):
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    lines = [line if len(line) <= longest else line[:max(longest - 1, 1)] + "…" for line in lines]
    if len(lines) > _MAX_LABEL_LINES:
        lines = lines[:_MAX_LABEL_LINES]
        last = lines[-1]
        lines[-1] = (last[:max(chars - 1, 1)] if len(last) >= chars else last) + "…"
    return lines


class _Frame:
    """x slots, the y scale and the category labels shared by the three drawings."""

    def __init__(self, points: Sequence[Point], low: float, high: float, width: int, below: int = 0):
        self.points, self.width = points, width
        self.slot = (width - 2 * _SIDE) / len(points)
        # Average glyph ~0.6 em for mixed text (Inter / Segoe UI), ~0.5 em for one lowercase word.
        chars = max(4, int(self.slot / (_LABEL_FONT * 0.6)))
        longest = max(chars, int(self.slot / (_LABEL_FONT * 0.5)))
        self.labels = [_wrap(point.label, chars, longest) for point in points]
        self.low, self.high = (low, high) if high > low else (low, low + 1)
        self.plot_bottom = _TOP + _PLOT_HEIGHT
        self.label_top = self.plot_bottom + 6 + below
        self.height = self.label_top + _LINE_GAP * max(len(lines) for lines in self.labels) + 6
        self.value_font = 10.5 if len(points) <= 8 else 9.5

    def x(self, index: int) -> float:
        return _SIDE + self.slot * (index + 0.5)

    def y(self, value: float) -> float:
        return _TOP + (self.high - value) / (self.high - self.low) * _PLOT_HEIGHT

    def svg(self, title: str, palette: ChartPalette, marks: Iterable[str]) -> str:
        texts = []
        for index, lines in enumerate(self.labels):
            spans = "".join(f"<tspan x=\"{_n(self.x(index))}\" dy=\"{_LINE_GAP if k else 0}\">{_e(line)}</tspan>"
                            for k, line in enumerate(lines))
            texts.append(f"<text y=\"{_n(self.label_top + _LINE_GAP - 2)}\" text-anchor=\"middle\" "
                         f"font-size=\"{_LABEL_FONT}\" fill=\"{palette.muted}\">{spans}</text>")
        return (f"<svg class=\"pz-svg\" xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 {self.width} "
                f"{_n(self.height)}\" role=\"img\" aria-label=\"{_e(title)}\" font-family=\"{_e(palette.font)}\">"
                + "".join(marks) + "".join(texts) + "</svg>")

    def value_text(self, index: int, y: float, text: str, palette: ChartPalette, weight: int = 700) -> str:
        return (f"<text x=\"{_n(self.x(index))}\" y=\"{_n(y)}\" text-anchor=\"middle\" font-size=\"{self.value_font}\" "
                f"font-weight=\"{weight}\" fill=\"{palette.ink}\">{_e(text)}</text>")


def _rule(frame: _Frame, y: float, palette: ChartPalette) -> str:
    return (f"<line x1=\"{_SIDE}\" x2=\"{frame.width - _SIDE}\" y1=\"{_n(y)}\" y2=\"{_n(y)}\" "
            f"stroke=\"{palette.grid}\" stroke-width=\"1.2\"/>")


def _bar(x: float, top: float, bottom: float, width: float, fill: str, tip: str) -> str:
    height = max(bottom - top, 1.0)
    return (f"<rect x=\"{_n(x - width / 2)}\" y=\"{_n(top)}\" width=\"{_n(width)}\" height=\"{_n(height)}\" rx=\"3\" "
            f"fill=\"{fill}\"><title>{_e(tip)}</title></rect>")


def columns(points: Sequence[Point], title: str, palette: ChartPalette, width: int = MAIN_WIDTH) -> str:
    """Vertical columns from zero, in the given order; negative values hang below the zero line."""
    values = [p.value for p in points]
    negative = any(v < 0 for v in values)
    frame = _Frame(points, min(0.0, *values), max(0.0, *values), width, below=14 if negative else 0)
    bar_width = min(frame.slot * 0.62, 56)
    zero = frame.y(0)
    marks = []
    for index, point in enumerate(points):
        level = frame.y(point.value)
        fill = palette.negative if point.value < 0 else palette.primary
        marks.append(_bar(frame.x(index), min(zero, level), max(zero, level), bar_width, fill,
                          f"{point.label}: {point.exact}"))
        label_y = level - 5 if point.value >= 0 else level + frame.value_font + 3
        marks.append(frame.value_text(index, label_y, point.display, palette))
    marks.append(_rule(frame, zero, palette))
    return frame.svg(title, palette, marks)


def line(points: Sequence[Point], title: str, palette: ChartPalette, width: int = MAIN_WIDTH) -> str:
    """A line over the given order, scaled to the points' own range (it shows the variation, not the level)."""
    values = [p.value for p in points]
    low, high = min(values), max(values)
    span = (high - low) or (abs(high) or 1.0)
    frame = _Frame(points, low - span * 0.3, high + span * 0.12, width)
    xy = [(frame.x(i), frame.y(p.value)) for i, p in enumerate(points)]
    path = " ".join(f"{_n(x)},{_n(y)}" for x, y in xy)
    bottom = frame.plot_bottom
    area = f"{_n(xy[0][0])},{_n(bottom)} {path} {_n(xy[-1][0])},{_n(bottom)}"
    marks = [f"<polygon points=\"{area}\" fill=\"{palette.primary_soft}\"/>", _rule(frame, bottom, palette),
             f"<polyline points=\"{path}\" fill=\"none\" stroke=\"{palette.primary}\" stroke-width=\"2.5\" "
             f"stroke-linejoin=\"round\" stroke-linecap=\"round\"/>"]
    for index, (point, (x, y)) in enumerate(zip(points, xy)):
        marks.append(f"<circle cx=\"{_n(x)}\" cy=\"{_n(y)}\" r=\"3.6\" fill=\"{palette.surface}\" "
                     f"stroke=\"{palette.primary}\" stroke-width=\"2\"><title>{_e(f'{point.label}: {point.exact}')}"
                     f"</title></circle>")
        # Above a peak or a rise, below a dip: the label never sits on the segments that reach the point.
        neighbours = [values[i] for i in (index - 1, index + 1) if 0 <= i < len(values)]
        above = not neighbours or point.value >= sum(neighbours) / len(neighbours)
        marks.append(frame.value_text(index, y - 9 if above else y + frame.value_font + 7, point.display, palette))
    return frame.svg(title, palette, marks)


def waterfall(points: Sequence[Point], totals: Iterable[str], title: str, palette: ChartPalette,
              width: int = MAIN_WIDTH) -> str:
    """A cascade: totals stand on zero, each step floats from the running level; dashed connectors join them."""
    marked = set(totals)
    spans, running = [], 0.0
    for point in points:
        if point.label in marked:
            spans.append((0.0, point.value))
            running = point.value
        else:
            spans.append((running, running + point.value))
            running += point.value
    levels = [level for span in spans for level in span]
    frame = _Frame(points, min(0.0, *levels), max(0.0, *levels), width)
    bar_width = min(frame.slot * 0.62, 64)
    marks = [_rule(frame, frame.y(0), palette)]
    for index, (point, (start, end)) in enumerate(zip(points, spans)):
        top, bottom = sorted((frame.y(start), frame.y(end)))
        if point.label in marked:
            fill = palette.primary
        else:
            fill = palette.negative if point.value < 0 else palette.positive
        marks.append(_bar(frame.x(index), top, bottom, bar_width, fill, f"{point.label}: {point.exact}"))
        marks.append(frame.value_text(index, top - 5, point.display, palette))
        if index + 1 < len(points):
            level = frame.y(end)
            marks.append(f"<line x1=\"{_n(frame.x(index) + bar_width / 2)}\" x2=\"{_n(frame.x(index + 1) - bar_width / 2)}\" "
                         f"y1=\"{_n(level)}\" y2=\"{_n(level)}\" stroke=\"{palette.muted}\" stroke-width=\"1\" "
                         f"stroke-dasharray=\"3 3\"/>")
    return frame.svg(title, palette, marks)
