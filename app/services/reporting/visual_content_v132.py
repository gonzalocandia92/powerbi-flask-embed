"""Semantic visual components of ``FinalReport`` 1.3.2: three more chart variants.

1.3.2 is 1.3.1 plus three ``bar_chart`` variants; nothing else changes (refs, cards, limits, materialization):

    columns     vertical columns in the series' own order (a month-by-month evolution)
    line        a line over the series' own order (a ratio over time, e.g. the gross margin by month)
    waterfall   a cascade: the first item is a starting total, each following item adds its signed value, and every
                label listed in ``totals`` is a subtotal drawn from zero (e.g. Ventas -> costos -> Margen -> gastos ->
                Resultado)

A waterfall must ADD UP: every total equals the running sum of what precedes it (``waterfall_problem``). The check is
part of the model, so it holds whatever the figure policy is and for every stored document: a cascade that does not
close would draw a false story, so it is rejected instead of drawn. Like every chart, the figures stay materialized
in ``items`` (the renderer never resolves evidence).

1.3.1 models are untouched (stored 1.3.1 documents keep validating); only the chart block is redefined here.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import Field, model_validator

from .report_content import BulletListBlock, CalloutBlock, ParagraphBlock, TableBlock
from .visual_content import MAX_CHART_ITEMS, AnnotationBlock
from .visual_content_v131 import BarChartBlock131, MetricCardsBlock131, PullQuoteBlock131

# Variants whose items keep the series' order and whose labels must be unique (one point per label).
ORDERED_VARIANTS = ("columns", "line", "waterfall")
MIN_ITEMS = {"columns": 2, "line": 3, "waterfall": 3}
# A total may differ from the running sum by rounding only: 0,1 % of the largest figure of the chart (at least 1 cent).
WATERFALL_TOLERANCE = 0.001


def waterfall_problem(items, totals) -> str | None:
    """Why ``items`` (label/value, in order) with ``totals`` (labels) is not a cascade that adds up; ``None`` if it is."""
    if len(items) < MIN_ITEMS["waterfall"]:
        return f"una cascada necesita al menos {MIN_ITEMS['waterfall']} filas"
    marked = set(totals)
    unknown = sorted(marked - {item.label for item in items})
    if unknown:
        return f"totals nombra etiquetas que no están en la cascada: {unknown}"
    if items[0].label not in marked or items[-1].label not in marked:
        return "la primera y la última fila de una cascada deben ser totales (estar en totals)"
    if all(item.label in marked for item in items):
        return "una cascada necesita al menos un paso entre totales"
    tolerance = max(0.01, WATERFALL_TOLERANCE * max(abs(item.value) for item in items))
    running = items[0].value
    for item in items[1:]:
        if item.label not in marked:
            running += item.value
        elif abs(item.value - running) > tolerance:
            return (f"la cascada no cierra: {item.label!r} ({item.formatted_value}) no es la suma acumulada de las filas "
                    f"anteriores; elegí en labels sólo filas que sumen entre sí (los costos con signo negativo) o usá "
                    f"otro variant")
        else:
            running = item.value
    return None


class BarChartBlock132(BarChartBlock131):
    variant: Literal["bars", "ranking", "distribution", "columns", "line", "waterfall"] = "bars"
    # waterfall only: the labels drawn as totals (from zero). Every other item is a step.
    totals: Annotated[list[Annotated[str, Field(min_length=1, max_length=200)]],
                      Field(max_length=MAX_CHART_ITEMS)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _variant_shape(self) -> "BarChartBlock132":
        if self.totals and self.variant != "waterfall":
            raise ValueError("totals sólo corresponde a variant 'waterfall'")
        if self.variant not in ORDERED_VARIANTS:
            return self
        if self.secondary_series_ref is not None or self.secondary_label:
            raise ValueError(f"variant {self.variant!r} no admite serie secundaria")
        labels = [item.label for item in self.items]
        if len(set(labels)) != len(labels):
            raise ValueError(f"variant {self.variant!r} necesita etiquetas únicas (una por punto)")
        if len(labels) < MIN_ITEMS[self.variant]:
            raise ValueError(f"variant {self.variant!r} necesita al menos {MIN_ITEMS[self.variant]} filas")
        if self.variant == "waterfall":
            problem = waterfall_problem(self.items, self.totals)
            if problem:
                raise ValueError(problem)
        return self


ReportBlock132 = Annotated[
    Union[ParagraphBlock, BulletListBlock, TableBlock, CalloutBlock, PullQuoteBlock131, AnnotationBlock,
          MetricCardsBlock131, BarChartBlock132],
    Field(discriminator="type"),
]
