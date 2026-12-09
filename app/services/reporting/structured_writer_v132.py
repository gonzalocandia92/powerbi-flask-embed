"""Structured writer for ``FinalReport`` 1.3.2: the 1.3.1 writer plus three chart variants.

Everything 1.3.1 does (typed refs, materialization, type-aware repair, figure policy) is reused as is; 1.3.2 changes
only:

* the rules: the ``bar_chart`` paragraph also explains ``columns`` / ``line`` / ``waterfall``, ``labels`` (which rows
  of the series to show, in order) and ``totals`` (the subtotals of a cascade, which must add up);
* the JSON schema the model receives and validates against (``FinalReportV132``);
* chart materialization honours ``labels``.

The rules are DERIVED from the 1.3.1 text by exact replacements (``_derive``): a 1.3.1 rule edited later reaches 1.3.2
too, and an edit that breaks a replacement fails at import instead of silently shipping a stale prompt.
"""
from __future__ import annotations

import json
import re

from .composed_report import ComposedReportInput
from .final_report_v132 import FinalReportV132, final_report_v132_json_schema
from .structured_writer_v131 import _RULES, LLMStructuredReportWriterV131, parse_structured_report
from .figure_policy import STRICT, FigurePolicy
from .table_policy import UNLIMITED, TablePolicy

# ".2": the configured table row limit (``table_policy``) is stated in the rules and enforced.
STRUCTURED_WRITER_PROMPT_VERSION_132 = "structured-writer-v132.2"

_CHARTS_132 = (
    '  bar_chart: variant "bars" (proporcional al máximo), "ranking" (lista numerada con columna secundaria opcional, '
    'p. ej. variación junto a participación; secondary_series_ref debe ser una serie con las mismas etiquetas), '
    '"distribution" (participación sobre el total mostrado), "columns" (columnas verticales en el orden de la serie: '
    'una evolución en el tiempo, p. ej. ventas por mes; no para rankings), "line" (línea en el orden de la serie: un '
    'ratio o indicador a lo largo del tiempo, p. ej. margen bruto % por mes; al menos 3 puntos) o "waterfall" (cascada: '
    'parte de un total, cada fila siguiente suma su valor con signo y las filas listadas en totals son subtotales '
    'dibujados desde cero; p. ej. Ventas -> Costo de ventas -> Margen bruto -> gastos -> Resultado operativo). '
    'columns, line y waterfall no admiten serie secundaria y necesitan etiquetas únicas (una por punto). series_ref es '
    'un SeriesRef. DEJÁ items VACÍO ([]): el sistema lo completa con los valores exactos de la serie. labels '
    '(opcional): las etiquetas EXACTAS de la serie a mostrar, en ese orden; si lo omitís se muestran todas (hasta 15). '
    'waterfall: totals = las etiquetas que son totales (la primera y la última fila deben serlo) y la cascada DEBE '
    'cerrar: cada total es la suma de las filas anteriores desde el total previo. Elegí en labels sólo filas que sumen '
    'entre sí (los costos vienen con signo negativo) y dejá afuera las filas informativas que no forman parte de la '
    'cuenta; si la serie no cierra, usá otro variant o una tabla. Una evolución mensual se lee mejor como columns, un '
    'ratio en el tiempo como line y un estado de resultados como waterfall. Máximo 3 bar_chart por sección.')


def _derive(text: str) -> str:
    def once(source: str, pattern: str, replacement: str) -> str:
        result, count = re.subn(pattern, lambda _match: replacement, source, flags=re.S)
        if count != 1:
            raise RuntimeError(f"1.3.2 writer rules: expected one match of {pattern!r} in the 1.3.1 rules, got {count}")
        return result

    text = once(text, r"devolver un FinalReport 1\.3\.1 \(JSON\)", "devolver un FinalReport 1.3.2 (JSON)")
    text = once(text, r'cumpla el schema \(schema_version "1\.3\.1"\)', 'cumpla el schema (schema_version "1.3.2")')
    text = once(text, r"bar_chart \{variant, title, series_ref, secondary_series_ref opcional, secondary_label, items, "
                      r"source_section_keys\}",
                "bar_chart {variant, title, series_ref, secondary_series_ref opcional, secondary_label, labels opcional, "
                "totals (sólo waterfall), items, source_section_keys}")
    return once(text, r'  bar_chart: variant "bars".*?Máximo 3 bar_chart por sección\.', _CHARTS_132)


RULES_132 = _derive(_RULES)


def build_system_prompt(extra_rules: str = "") -> str:
    """``extra_rules``: configured rules (e.g. ``TablePolicy.prompt_rule``) placed after the fixed ones."""
    schema = json.dumps(final_report_v132_json_schema(), ensure_ascii=False, separators=(",", ":"))
    extra = f"\n{extra_rules}" if extra_rules else ""
    return f"{RULES_132}{extra}\nSCHEMA JSON DE SALIDA (FinalReport, schema_version \"1.3.2\"):\n{schema}\n"


def parse_structured_report_v132(text: str, composed: ComposedReportInput, figures: FigurePolicy = STRICT,
                                 tables: TablePolicy = UNLIMITED) -> tuple[FinalReportV132 | None, list[str]]:
    return parse_structured_report(text, composed, figures, model=FinalReportV132, chart_labels=True, tables=tables)


class LLMStructuredReportWriterV132(LLMStructuredReportWriterV131):
    report_schema_version = "1.3.2"
    prompt_version = STRUCTURED_WRITER_PROMPT_VERSION_132

    def _build_system_prompt(self) -> str:
        return build_system_prompt(self.tables.prompt_rule())

    def _parse(self, text: str, composed: ComposedReportInput):
        return parse_structured_report_v132(text, composed, self.figures, self.tables)
