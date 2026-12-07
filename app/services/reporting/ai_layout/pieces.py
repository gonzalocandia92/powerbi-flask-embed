"""Server pieces of a design system: the markup of the report content a layout reference expands to.

The model places references (``<k-block>``, ``<k-metric>``, ``<k-attention>``…); the expander fills each one with
markup built from the verified report by the server pieces the design system names in its manifest
(``server_pieces``). Two sets exist, each reusing a deterministic renderer's frozen helpers:

* ``html-v3`` (default; ``aklara-editorial``): html-v3's cards, bars and tables. The 1.3.2 ordered variants
  (``columns``, ``line``, ``waterfall``) are shown as plain bars with the same figures;
* ``html-v5`` (``aklara-pulso``): html-v5's tiles, cards and tables, and the 1.3.2 variants drawn as inline SVG
  (``svg_charts``) with the design system's own theme. Inside a ``narrow`` component they use the narrow canvas.

Each set also declares the markup it emits beyond the audit's base allowlist (``MarkupPolicy``): the final audit
accepts exactly that and nothing else. Adding a set = one class here + its id in ``PIECES``; the expander, the
validator and the audit do not change.

Pure: no Flask, no DB, no LLM.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from ..design_systems import DesignSystem
from ..html_renderer_v3 import _NOTE_TITLES, _SEVERITY, HtmlReportRendererV3, _e, _paragraphs
from ..html_renderer_v5 import HtmlReportRendererV5
from ..svg_charts import ChartPalette
from .catalog import EMPTY_ATTENTION_TEXT

_ORDERED_VARIANTS = ("columns", "line", "waterfall")
_PERCENT = r"\d{1,3}(?:\.\d)?%"
_COLOR = r"#[0-9a-fA-F]{6}"


class UnknownServerPiecesError(LookupError):
    """A design system names server pieces this module does not provide."""


@dataclass(frozen=True)
class MarkupPolicy:
    """What a set of server pieces emits beyond the audit's base allowlist.

    ``tags``: extra HTML elements; ``attributes``: free-text attributes and the elements that may carry them;
    ``styles``: ``(element, class, full-match pattern)`` of the only inline styles allowed; ``svg``: inline SVG
    drawings (checked by the audit against its own strict SVG allowlist).
    """
    tags: frozenset[str] = frozenset()
    attributes: dict[str, frozenset[str]] = field(default_factory=dict)
    styles: tuple[tuple[str, str, re.Pattern], ...] = ()
    svg: bool = False

    def style_allowed(self, tag: str, classes: list[str], value: str) -> bool:
        return any(tag == element and css in classes and pattern.fullmatch(value)
                   for element, css, pattern in self.styles)


class ServerPieces:
    """Interface of a set of pieces (one instance per expansion; deterministic)."""

    id = ""
    markup = MarkupPolicy()

    def __init__(self, design_system: DesignSystem):
        self.system = design_system

    def block(self, block, *, narrow: bool = False) -> str:
        raise NotImplementedError

    def metric(self, metric, variant: str) -> str:
        raise NotImplementedError

    def attention(self, point) -> str:
        raise NotImplementedError

    def no_attention(self) -> str:
        raise NotImplementedError

    def methodology(self, notes) -> str:
        raise NotImplementedError

    def unavailable(self, html: str) -> str:
        """Wraps a text of an unavailable section: the "no data" state stays visible whatever style was chosen."""
        raise NotImplementedError


def _metric_view(metric) -> SimpleNamespace:
    """A hero highlight or a metric card, seen through the fields a card reads (a highlight lacks some)."""
    return SimpleNamespace(
        label=metric.label, value=metric.value, secondary_value=getattr(metric, "secondary_value", None),
        supporting_text=getattr(metric, "supporting_text", None), trend=getattr(metric, "trend", None),
        impact=getattr(metric, "impact", None))


class HtmlV3Pieces(ServerPieces):
    id = "html-v3"
    markup = MarkupPolicy(styles=(("span", "bar-fill", re.compile(f"width:{_PERCENT}")),))

    def __init__(self, design_system: DesignSystem):
        super().__init__(design_system)
        self._v3 = HtmlReportRendererV3()  # only its block/card helpers are used; its theme is irrelevant

    def block(self, block, *, narrow: bool = False) -> str:
        if getattr(block, "type", None) == "bar_chart" and block.variant in _ORDERED_VARIANTS:
            # html-v3 has no drawing for them: plain bars with the same items and figures (its markup names the
            # variant, and only the declared ones are styled). ``model_copy`` skips validation on purpose: the copy
            # keeps a waterfall's ``totals`` and is only read by html-v3's bar markup.
            block = block.model_copy(update={"variant": "bars"})
        return self._v3._block(block)

    def metric(self, metric, variant: str) -> str:
        if variant == "hero":
            text = (f"<div class=\"hero-stat-text\">{_e(metric.supporting_text)}</div>"
                    if getattr(metric, "supporting_text", None) else "")
            return (f"<aside class=\"hero-stat\"><div class=\"hero-stat-value\">{_e(metric.value)}</div>"
                    f"<div class=\"hero-stat-label\">{_e(metric.label)}</div>{text}</aside>")
        return self._v3._card(_metric_view(metric), "metric" if variant == "strip" else "card")

    def attention(self, point) -> str:
        css, label = _SEVERITY[point.severity]
        return (f"<div class=\"attn {css}\"><div class=\"badge\">Prioridad {label}</div>"
                f"<h3>{_e(point.title)}</h3>{_paragraphs(point.text)}</div>")

    def no_attention(self) -> str:
        return f"<p class=\"annotation\">{_e(EMPTY_ATTENTION_TEXT)}</p>"

    def methodology(self, notes) -> str:
        items = "".join(f"<li><strong>{_e(_NOTE_TITLES[note.kind])}:</strong> {_e(note.text)}</li>" for note in notes)
        return f"<div class=\"notes\"><ul>{items}</ul></div>"

    def unavailable(self, html: str) -> str:
        return f"<div class=\"unavailable\" role=\"note\">{html}</div>"


class HtmlV5Pieces(ServerPieces):
    id = "html-v5"
    markup = MarkupPolicy(
        tags=frozenset({"colgroup", "col"}),
        attributes={"title": frozenset({"div"})},  # the exact figure behind a compacted one (screen hover)
        styles=(
            ("span", "pz-fill", re.compile(f"width:{_PERCENT}")),
            ("span", "pz-seg", re.compile(f"width:{_PERCENT};background:{_COLOR}")),
            ("span", "pz-swatch", re.compile(f"background:{_COLOR}")),
        ),
        svg=True,
    )

    def __init__(self, design_system: DesignSystem):
        super().__init__(design_system)
        self._v5 = HtmlReportRendererV5(design_system.theme)
        self._palette = ChartPalette.from_theme(design_system.theme)

    def block(self, block, *, narrow: bool = False) -> str:
        return self._v5._block(block, self._palette, narrow)

    def metric(self, metric, variant: str) -> str:
        if variant == "hero":
            return self._v5._stat(_metric_view(metric))
        return self._v5._tile(_metric_view(metric))

    def attention(self, point) -> str:
        return self._v5._attention_card(point)

    def no_attention(self) -> str:
        return f"<p class=\"pz-annot\">{_e(EMPTY_ATTENTION_TEXT)}</p>"

    def methodology(self, notes) -> str:
        items = "".join(f"<li><strong>{_e(_NOTE_TITLES[note.kind])}:</strong> {_e(note.text)}</li>" for note in notes)
        return f"<div class=\"pz-notes\"><ul>{items}</ul></div>"

    def unavailable(self, html: str) -> str:
        return f"<div class=\"pz-unavailable\" role=\"note\">{html}</div>"


PIECES: dict[str, type[ServerPieces]] = {HtmlV3Pieces.id: HtmlV3Pieces, HtmlV5Pieces.id: HtmlV5Pieces}


def pieces_class(design_system: DesignSystem) -> type[ServerPieces]:
    name = design_system.manifest.server_pieces
    try:
        return PIECES[name]
    except KeyError:
        raise UnknownServerPiecesError(f"{design_system.ref} names unknown server pieces {name!r}") from None


def server_pieces(design_system: DesignSystem) -> ServerPieces:
    """The pieces ``design_system`` declares, bound to it. Raises ``UnknownServerPiecesError``."""
    return pieces_class(design_system)(design_system)
