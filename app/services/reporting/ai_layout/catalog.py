"""``ReferenceCatalog``: every piece of a ``FinalReport`` 1.3.1 the layout can place, by reference.

The model never copies report content: it writes ``<k-text ref="section:ventas.summary" as="lede">`` and the
expander inserts the text. This module is the single place that knows how a ref maps to a report object:

    title · subtitle · period                                  report header
    hero.headline · hero.deck · hero.metadata · hero.highlights · hero.highlight
    metric:<key>                                               metric_strip metrics
    section:<key>.title · section:<key>.summary
    section:<key>.block:<i> · section:<key>.secondary:<i>      section blocks (atomic: table, chart, cards…)
    attention:<i> · attention:*                                attention points (``*`` = all of them, in order)
    notes · methodology
    attention.title · notes.title · methodology.title          fixed headings (optional)

``period`` is optional when the hero brings its own chips (``hero.metadata``) and ``hero.highlight`` when a strip
metric shows the same figure: the deterministic presentation (html-v5) shows each of those only once too.

Each entry says what tag can place it (``kind``), whether the layout MUST place it (``required``) and a short
preview for the prompt. Composite refs (``attention:*``) ``cover`` their atomic pieces; coverage is counted on
atomic refs. Reads only materialized fields (like html-v3): evidence refs are never resolved here.

Pure: no Flask, no DB, no LLM.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..figure_display import repeated_highlight

# Kinds: the five text kinds (see design_systems.manifest.TEXT_KINDS) plus the non-text pieces.
KIND_METRIC, KIND_BLOCK, KIND_ATTENTION, KIND_METHODOLOGY = "metric", "block", "attention", "methodology"

# Reference tag -> kinds it can place.
TAG_KINDS: dict[str, frozenset[str]] = {
    "k-text": frozenset({"line", "paragraphs", "period", "list", "chips"}),
    "k-metric": frozenset({KIND_METRIC}),
    "k-block": frozenset({KIND_BLOCK}),
    "k-attention": frozenset({KIND_ATTENTION}),
    "k-methodology": frozenset({KIND_METHODOLOGY}),
}

FIXED_TEXTS = {"attention.title": "Puntos de atención", "notes.title": "Notas",
               "methodology.title": "Notas y metodología"}
EMPTY_ATTENTION_TEXT = "No se identificaron puntos que requieran atención especial."
ALL_ATTENTION = "attention:*"
_PREVIEW_CHARS = 90


def _preview(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= _PREVIEW_CHARS else text[:_PREVIEW_CHARS - 1] + "…"


_TRENDS = {"up": "en alza", "down": "en baja", "stable": "estable"}
_IMPACTS = {"positive": "favorable", "negative": "desfavorable"}


def _metric_preview(metric) -> str:
    """Value plus what the designer needs for emphasis: comparison, direction and whether it is good news."""
    parts = [f"{metric.label}: {metric.value}"]
    if getattr(metric, "secondary_value", None):
        parts.append(metric.secondary_value)
    signals = [_TRENDS.get(getattr(metric, "trend", None) or ""), _IMPACTS.get(getattr(metric, "impact", None) or "")]
    if any(signals):
        parts.append(", ".join(filter(None, signals)))
    return " · ".join(parts)


@dataclass(frozen=True)
class CatalogEntry:
    ref: str
    kind: str
    required: bool
    preview: str
    value: Any = field(compare=False, repr=False)       # the report object / text the expander renders
    covers: tuple[str, ...] = ()                         # atomic refs a composite ref places
    in_unavailable_section: bool = False                 # summary of a section with status "unavailable"

    @property
    def atomic(self) -> tuple[str, ...]:
        return self.covers or (self.ref,)


@dataclass(frozen=True)
class SectionRefs:
    """What ``<k-section>`` needs to expand its macro."""
    ref: str
    layout: str
    status: str
    blocks: tuple[str, ...]
    secondary: tuple[str, ...]


class ReferenceCatalog:
    def __init__(self, entries: list[CatalogEntry], sections: list[SectionRefs]):
        self._entries = {entry.ref: entry for entry in entries}
        self._sections = {section.ref: section for section in sections}

    # -- construction ------------------------------------------------------------------------------------
    @classmethod
    def from_report(cls, report) -> "ReferenceCatalog":
        entries: list[CatalogEntry] = []
        sections: list[SectionRefs] = []

        def add(ref, kind, value, *, required=True, preview="", **extra):
            entries.append(CatalogEntry(ref, kind, required, _preview(preview), value, **extra))

        add("title", "line", report.title, preview=report.title)
        if report.subtitle:
            add("subtitle", "line", report.subtitle, preview=report.subtitle)
        # Pieces the deterministic presentation shows only once are optional when they repeat another piece:
        # the period when the hero brings its own chips, and a highlight that a strip metric already shows.
        hero = next((item for item in report.items if item.type == "hero"), None)
        chips = hero is not None and bool(hero.metadata)
        repeated = repeated_highlight(report)
        period = report.period
        if period.label or period.start or period.end or period.comparison_label:
            preview = " · ".join(filter(None, (period.label, period.start, period.end, period.comparison_label)))
            add("period", "period", period, required=not chips,
                preview=preview + (" (opcional: hero.metadata ya trae el período)" if chips else ""))

        for item in report.items:
            kind = item.type
            if kind == "hero":
                add("hero.headline", "line", item.headline, preview=item.headline)
                if item.deck:
                    add("hero.deck", "paragraphs", item.deck, preview=item.deck)
                if item.metadata:
                    add("hero.metadata", "chips", list(item.metadata), preview=" · ".join(item.metadata))
                if item.highlights:
                    texts = [entry.text for entry in item.highlights]
                    add("hero.highlights", "list", texts, preview=" · ".join(texts))
                if item.highlight is not None:
                    note = f" (opcional: misma cifra que metric:{repeated})" if repeated else ""
                    add("hero.highlight", KIND_METRIC, item.highlight, required=repeated is None,
                        preview=f"{item.highlight.label}: {item.highlight.value}{note}")
            elif kind == "metric_strip":
                for metric in item.metrics:
                    add(f"metric:{metric.key}", KIND_METRIC, metric, preview=_metric_preview(metric))
            elif kind == "section":
                ref = f"section:{item.key}"
                add(f"{ref}.title", "line", item.title, preview=item.title)
                add(f"{ref}.summary", "paragraphs", item.summary, preview=item.summary,
                    in_unavailable_section=item.status == "unavailable")
                blocks, secondary = [], []
                for name, source, bucket in (("block", item.blocks, blocks), ("secondary", item.secondary_blocks,
                                                                               secondary)):
                    for index, block in enumerate(source):
                        block_ref = f"{ref}.{name}:{index}"
                        add(block_ref, KIND_BLOCK, block, preview=_block_preview(block))
                        bucket.append(block_ref)
                sections.append(SectionRefs(ref, item.layout, item.status, tuple(blocks), tuple(secondary)))
            elif kind == "attention_grid":
                add("attention.title", "line", FIXED_TEXTS["attention.title"], required=False,
                    preview=FIXED_TEXTS["attention.title"])
                points = []
                for index, point in enumerate(item.points):
                    add(f"attention:{index}", KIND_ATTENTION, point,
                        preview=f"[{point.severity}] {point.title}")
                    points.append(f"attention:{index}")
                if points:
                    entries.append(CatalogEntry(ALL_ATTENTION, KIND_ATTENTION, False, f"{len(points)} puntos",
                                                None, covers=tuple(points)))
                else:  # an empty grid still says so, as html-v3 does
                    add(ALL_ATTENTION, KIND_ATTENTION, None, preview=EMPTY_ATTENTION_TEXT)
            elif kind == "notes":
                add("notes.title", "line", FIXED_TEXTS["notes.title"], required=False, preview=FIXED_TEXTS["notes.title"])
                add("notes", "paragraphs", item.text, preview=item.text)
            elif kind == "methodology_notes" and item.notes:
                add("methodology.title", "line", FIXED_TEXTS["methodology.title"], required=False,
                    preview=FIXED_TEXTS["methodology.title"])
                add("methodology", KIND_METHODOLOGY, list(item.notes), preview=_preview(item.notes[0].text))
        return cls(entries, sections)

    # -- lookups ---------------------------------------------------------------------------------------------
    def get(self, ref: str) -> CatalogEntry | None:
        return self._entries.get(ref)

    def section(self, ref: str) -> SectionRefs | None:
        return self._sections.get(ref)

    def entries(self) -> tuple[CatalogEntry, ...]:
        return tuple(self._entries.values())

    def required_atomic(self) -> tuple[str, ...]:
        """Atomic refs the layout must place exactly once (a required composite counts as itself)."""
        return tuple(entry.ref for entry in self._entries.values() if entry.required)

    def describe(self, column_limits=None) -> list[dict[str, Any]]:
        """JSON-safe listing for the prompt: ref, tag, kind, required, preview (and section layouts).

        With the design system's ``column_limits``, a block too long for a column or a grid says so up front
        (``full_width_only``) instead of being found by the validator after a whole attempt.
        """
        listing = []
        for entry in self._entries.values():
            tag = next(tag for tag, kinds in TAG_KINDS.items() if entry.kind in kinds)
            row = {"ref": entry.ref, "tag": tag, "kind": entry.kind, "required": entry.required,
                   "preview": entry.preview}
            if column_limits is not None and entry.kind == KIND_BLOCK and over_column_limit(entry.value,
                                                                                            column_limits):
                row["full_width_only"] = True
            if entry.covers:
                row["covers"] = list(entry.covers)
            listing.append(row)
        for section in self._sections.values():
            listing.append({"ref": section.ref, "tag": "k-section", "kind": "section", "required": False,
                            "preview": f"layout sugerido: {section.layout}; estado: {section.status}"})
        return listing


def _block_preview(block) -> str:
    kind = block.type
    if kind == "table":
        return f"tabla ({len(block.rows)} filas): {block.caption or ', '.join(c.label for c in block.columns)}"
    if kind == "bar_chart":
        return f"gráfico {block.variant} ({len(block.items)} barras): {block.title}"
    if kind == "metric_cards":
        return f"tarjetas ({len(block.cards)}): " + ", ".join(card.label for card in block.cards)
    if kind == "bullet_list":
        return f"lista ({len(block.items)} ítems): {block.items[0]}"
    if kind == "callout":
        return f"aviso {block.severity}: {block.title}"
    if kind == "pull_quote":
        return f"cita: {block.text}"
    if kind in ("paragraph", "annotation"):
        return f"{'párrafo' if kind == 'paragraph' else 'anotación'}: {block.text}"
    return kind


_LIMIT_FIELDS = {"table_rows": "max_table_rows", "table_columns": "max_table_columns",
                 "chart_items": "max_chart_items", "list_items": "max_list_items"}


def over_column_limit(block, column_limits) -> bool:
    """Whether ``block`` is longer (or, a table, wider) than a column or a grid may hold."""
    return any(count > getattr(column_limits, _LIMIT_FIELDS[what]) for what, count in block_lengths(block))


def block_lengths(block) -> tuple[tuple[str, int], ...]:
    """(what, how many) for each dimension of a block that grows with data: rows (they are not split across PDF
    pages inside a column or grid) and table columns (a column is narrower than the page). Empty for short,
    fixed blocks."""
    if block.type == "table":
        return ("table_rows", len(block.rows)), ("table_columns", len(block.columns))
    if block.type == "bar_chart":
        return (("chart_items", len(block.items)),)
    if block.type == "bullet_list":
        return (("list_items", len(block.items)),)
    return ()
