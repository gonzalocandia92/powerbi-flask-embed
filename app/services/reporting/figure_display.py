"""Compact display of large figures for presentation (``html-v5``): ``203.010.481`` -> ``203,0 M``.

Pure, deterministic, stdlib only. It never invents a unit or a figure: it rewrites ONE number written in the es-AR
style of ``evidence.format_number`` (``.`` thousands, ``,`` decimals) and keeps whatever text surrounds it
(``$ 22.096.110,00`` -> ``$ 22,1 M``). Anything it cannot read with certainty is returned unchanged:

* more than one number, or a number not in es-AR grouping (``12,345.67``, ``1.2.3``);
* a number inside prose: only a short unit (8 characters) may come before or after it;
* percentages and points (``%``, ``pp``) and figures that already carry a magnitude (``M``, ``mil``, ``millones``);
* values below 10.000 (``1.077`` stays: it could not be told apart from a decimal anyway).

Rules: from 1.000.000 the figure is shown in millions with one decimal (``M``; two decimals below 0,1 M so a value
never reads as zero); between 10.000 and 1.000.000 a figure with decimals loses them (``126.356,75`` -> ``126.357``).
A chart is compacted as a whole, from its numeric values, so all its labels share one scale; if any label does not
match its own value the chart is left exactly as written.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

MILLION = 1_000_000
_ROUND_FROM = 10_000
# A figure carries at most a short unit around it (``$``, ``USD MEP``, ``días``); longer text is prose, left alone.
_MAX_AFFIX = 8
# One es-AR number: optional sign, grouped thousands (or plain digits) and optional decimals.
_NUMBER = re.compile(r"(?P<sign>[-+−–]?)(?P<gap>\s*)(?P<int>\d{1,3}(?:\.\d{3})+|\d+)(?:,(?P<dec>\d+))?")
_DIGIT = re.compile(r"\d")
_SKIP = re.compile(r"%|\bp\.?\s?p\b|\bm\b|\bmil\b|\bmill|\bmm\b|\bk\b|\bbn\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Figure:
    prefix: str
    sign: str          # sign and the space after it, as written
    value: float          # absolute value
    decimals: int
    suffix: str

    @property
    def signed(self) -> float:
        return -self.value if self.sign.strip() in ("-", "−", "–") else self.value


def _parse(text: str) -> _Figure | None:
    matches = list(_NUMBER.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    prefix, suffix = text[:match.start()], text[match.end():]
    if _DIGIT.search(prefix) or _DIGIT.search(suffix) or _SKIP.search(prefix + " " + suffix):
        return None
    if len(prefix.strip()) > _MAX_AFFIX or len(suffix.strip()) > _MAX_AFFIX:
        return None
    if suffix[:1] in (".", ",") and suffix[1:2].isdigit():   # e.g. a third separator: not one es-AR number
        return None
    integer = match.group("int").replace(".", "")
    decimals = match.group("dec") or ""
    value = float(f"{integer}.{decimals}" if decimals else integer)
    return _Figure(prefix, match.group("sign") + match.group("gap"), value, len(decimals), suffix)


def _es(value: float, decimals: int) -> str:
    text = f"{value:,.{decimals}f}"
    return text.replace(",", "\0").replace(".", ",").replace("\0", ".")


def _millions(value: float) -> str:
    """Absolute value in millions: one decimal, two below 0,1 M so nothing reads as zero."""
    if value == 0:
        return "0"
    decimals = 1 if value >= 0.1 * MILLION else 2
    return f"{_es(value / MILLION, decimals)} M"


def _render(figure: _Figure, body: str) -> str:
    return f"{figure.prefix}{figure.sign}{body}{figure.suffix}"


def compact_figure(text: str | None) -> str | None:
    """One displayed figure, compacted when that is certain; otherwise ``text`` unchanged."""
    if not text:
        return text
    figure = _parse(text)
    if figure is None:
        return text
    if figure.value >= MILLION:
        return _render(figure, _millions(figure.value))
    if figure.value >= _ROUND_FROM and figure.decimals:
        return _render(figure, _es(round(figure.value), 0))
    return text


def same_figure(left: str | None, right: str | None) -> bool:
    """Whether two displayed figures are the same text (spacing aside): the hero's highlight repeating a tile."""
    return bool(left and right) and " ".join(left.split()) == " ".join(right.split())


def repeated_highlight(report) -> str | None:
    """Key of a strip metric that shows the same figure as the hero's highlight, if any.

    Both presentations (html-v5 and the AI layout) show such a highlight once: in its tile, which carries the trend.
    """
    hero = next((item for item in report.items if item.type == "hero"), None)
    if hero is None or hero.highlight is None:
        return None
    for item in report.items:
        if item.type == "metric_strip":
            for metric in item.metrics:
                if same_figure(hero.highlight.value, metric.value):
                    return metric.key
    return None


def compact_series(values: list[float], labels: list[str]) -> list[str]:
    """The labels of one chart on a shared scale, or ``labels`` unchanged.

    ``values`` are the chart's numbers and ``labels`` their displays; each label must read as its own value
    (to the cent) or nothing is changed, so a label can never be rewritten into a different figure.
    """
    figures = [_parse(label) for label in labels]
    if not labels or any(f is None for f in figures):
        return list(labels)
    for figure, value in zip(figures, values):
        if not math.isfinite(value) or abs(figure.signed - value) > 0.005 + 1e-9 * abs(value):
            return list(labels)
    if max(abs(v) for v in values) >= MILLION:
        return [_render(f, _millions(f.value)) for f in figures]
    return [compact_figure(label) for label in labels]
