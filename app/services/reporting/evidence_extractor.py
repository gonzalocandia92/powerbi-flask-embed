"""Deterministic ``DAX result rows -> ReportEvidence``. No LLM, no Power BI, no DB, no layout.

Input is what ``AnalyticsExecutor`` already captured for the answer (``AnalyticsResult.dax_results``): a list
of ``{"rows": [...], "total_rows": int, "truncated": bool}`` where each row is a Power BI row
(``{"Sucursal[Nombre]": "San Martin", "[Ventas]": 20425450}``). The extractor reduces them to facts / series /
tables under the limits of ``evidence``; it never recomputes anything (no shares, no totals, no deltas): if a
share or a delta is in the evidence it is because the query returned it as a column.

Shape rules, per result:
* one row                      -> one fact per non-null column (numbers and short text);
* several rows                 -> one table, and one series per numeric column labelled by the PERIOD column
                                  when there is one (a month ``202511`` -> ``nov 2025``, a year, an ISO date), else
                                  by the FIRST text column (no series without a label column).

A period column is recognised by its name (año, mes, periodo, fecha...) AND by every value reading as a period; a
numeric one (``AñoMes`` = 202511) is then a label, never a series of its own. A year and a month in two columns
(``Anio`` = 2025, ``Mes`` = 9 or "Septiembre") are read together as one period (``sep 2025``); neither is a series.
Only the series label changes: the table keeps the raw value.

Which of these becomes a KPI, a bar chart or prose is decided later by the writer, inside the limits the
composer gives it.
"""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable

from .evidence import (
    MAX_FACTS_PER_SECTION, MAX_ITEMS_PER_SERIES, MAX_ROWS_PER_TABLE, MAX_SERIES_PER_SECTION, MAX_TABLE_COLUMNS,
    MAX_TABLES_PER_SECTION, EvidenceColumn, EvidenceFact, EvidenceProvenance, EvidenceSeries, EvidenceSeriesItem,
    EvidenceTable, ReportEvidence, format_number,
)

# Column names that suggest a proportion / variation. They only choose the DISPLAY unit (ratio -> "41,73 %")
# and only when every value is a plausible fraction; they never change the raw value.
_RATIO_HINT = re.compile(r"(%|pct|porc|share|particip|variaci|delta|crec|growth|margen|mix)", re.I)
_COMPARISON_HINT = re.compile(r"(variaci|delta|vs\b|cambio|diferenc|crec|growth|\bdif\b)", re.I)
_BRACKET = re.compile(r"\[([^\]]+)\]\s*$")
_PERIOD_HINT = re.compile(r"(a[ñn]o|anio|\bmes|periodo|período|period|fecha|date|month|year|ejercicio)", re.I)
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]00:00(?::00(?:\.0+)?)?)?$")
_MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
# A year and a month in two columns are ONE period. Column names are matched whole (as slugs), not by hint: a
# "Cantidad de meses" column holds 1..12 too, and it is a measure.
_YEAR_COLUMNS = frozenset({"ano", "anio", "anno", "year", "ejercicio"})
_MONTH_COLUMNS = frozenset({
    "mes", "month", "n_mes", "no_mes", "nro_mes", "numero_mes", "numero_de_mes", "mes_numero", "mes_nro", "mes_num",
    "month_number", "month_num", "nombre_mes", "nombre_del_mes", "mes_nombre", "month_name"})
_MONTH_WORDS = {word: index for index, words in enumerate(zip(
    _MONTHS,
    ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
     "noviembre", "diciembre"),
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
    ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"),
)) for word in words} | {"setiembre": 8, "sept": 8}


def _clean_label(column: str) -> str:
    match = _BRACKET.search(column)
    label = (match.group(1) if match else column).strip()
    return label or "Valor"


def _slug(text: str, fallback: str, limit: int = 36) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")[:limit].strip("_")
    return slug or fallback


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _unique(base: str, used: set[str]) -> str:
    key, index = base, 2
    while key in used:
        key, index = f"{base}_{index}", index + 1
    used.add(key)
    return key


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _cell(value: Any) -> float | int | str | None:
    if value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None  # NaN / Infinity are not data (and are not valid JSON)
    if _is_number(value):
        return value
    if isinstance(value, bool):
        return "Sí" if value else "No"
    return _clip(str(value).strip(), 300) or None


def _ratio_unit(label: str, values: Iterable[float | int]) -> str | None:
    numbers = list(values)
    if not numbers or not _RATIO_HINT.search(label):
        return None
    if all(abs(v) <= 10 for v in numbers) and any(not float(v).is_integer() for v in numbers):
        return "ratio"
    return None


def _period_labels(label: str, values: list[Any]) -> list[str] | None:
    """Readable labels when ``label`` names a period and EVERY value reads as one; otherwise ``None``.

    ``202511`` -> ``nov 2025``; ``2025`` -> ``2025``; ``2025-11-01`` -> ``nov 2025`` when every date is a first of
    month, else ``01/11/2025``.
    """
    if not values or not _PERIOD_HINT.search(label):
        return None
    dates = [_ISO_DATE.match(v) if isinstance(v, str) else None for v in values]
    if all(dates):
        parts = [(int(m.group(1)), int(m.group(2)), int(m.group(3))) for m in dates]
        if not all(1 <= month <= 12 and 1 <= day <= 31 for _, month, day in parts):
            return None
        if all(day == 1 for _, _, day in parts):
            return [f"{_MONTHS[month - 1]} {year}" for year, month, _ in parts]
        return [f"{day:02d}/{month:02d}/{year}" for year, month, day in parts]
    out = []
    for value in values:
        if not _is_number(value) or not float(value).is_integer():
            return None
        number = int(value)
        if 190001 <= number <= 210012 and 1 <= number % 100 <= 12:
            out.append(f"{_MONTHS[number % 100 - 1]} {number // 100}")
        elif 1900 <= number <= 2100:
            out.append(str(number))
        else:
            return None
    return out


def _month_index(value: Any) -> int | None:
    """0-based month for ``9`` or ``"Septiembre"`` / ``"sep"`` / ``"September"``; ``None`` for anything else."""
    if _is_number(value):
        return int(value) - 1 if float(value).is_integer() and 1 <= value <= 12 else None
    if isinstance(value, str):
        return _MONTH_WORDS.get(_slug(value, ""))
    return None


def _year(value: Any) -> int | None:
    return int(value) if _is_number(value) and float(value).is_integer() and 1900 <= value <= 2100 else None


def _year_month_labels(columns: list[str], labels: dict[str, str],
                       rows: list[dict[str, Any]]) -> tuple[tuple[str, ...], str, list[str]] | None:
    """``(label columns, label name, row labels)`` when a month column (with or without a year column) labels the rows.

    ``Anio`` = 2025 + ``Mes`` = 9 -> ``sep 2025``; a month alone -> ``sep``. Both columns are the label, so neither
    becomes a series: read separately, the year labelled every month alike and the month numbers were charted as
    if they were a measure.
    """
    month_column = next((c for c in columns if _slug(labels[c], "") in _MONTH_COLUMNS
                         and all(_month_index(r.get(c)) is not None for r in rows)), None)
    if month_column is None:
        return None
    months = [_MONTHS[_month_index(r.get(month_column))] for r in rows]
    year_column = next((c for c in columns if c != month_column and _slug(labels[c], "") in _YEAR_COLUMNS
                        and all(_year(r.get(c)) is not None for r in rows)), None)
    if year_column is None:
        return (month_column,), labels[month_column], months
    return ((year_column, month_column), f"{labels[year_column]} y {labels[month_column]}",
            [f"{month} {_year(r.get(year_column))}" for month, r in zip(months, rows)])


def _text_label(value: Any) -> str:
    return str(value or "(sin dato)").strip() or "(sin dato)"


def _with_other_dimensions(period: tuple[tuple[str, ...], str, list[str]], columns: list[str], numeric: set[str],
                           labels: dict[str, str], rows: list[dict[str, Any]]) -> tuple[tuple[str, ...], str, list[str]]:
    """Add the result's other model columns (``Sucursal[Nombre]``) to a period label, in query column order.

    A branch x month result labelled by the month alone repeats ``sep`` once per branch; ``San Martin · sep`` names
    the row. Text MEASURES (``[Atípico]``, no table before the bracket) are values, not dimensions: left out.
    """
    label_columns, label_name, row_labels = period
    others = [c for c in columns if c not in numeric and c not in label_columns and not c.lstrip().startswith("[")]
    if not others:
        return period
    parts = sorted([(min(columns.index(c) for c in label_columns), label_name, row_labels)]
                   + [(columns.index(c), labels[c], [_text_label(r.get(c)) for r in rows]) for c in others])
    return (label_columns + tuple(others), " y ".join(name for _, name, _ in parts),
            [" · ".join(values[i] for _, _, values in parts) for i in range(len(rows))])


class _Builder:
    def __init__(self) -> None:
        self.facts: list[EvidenceFact] = []
        self.series: list[EvidenceSeries] = []
        self.tables: list[EvidenceTable] = []
        self.truncations: list[str] = []
        self._fact_keys: set[str] = set()
        self._series_keys: set[str] = set()
        self._table_keys: set[str] = set()
        self._omitted = {"facts": 0, "series": 0, "tables": 0}
        # Series are chosen at ``build`` time, not as results arrive: one candidate list per multi-row result.
        self._series_candidates: list[list[tuple]] = []

    # ── single row -> facts ──────────────────────────────────────────────────────────────
    def add_single_row(self, row: dict[str, Any]) -> None:
        for column, raw in row.items():
            cell = _cell(raw)
            if cell is None:
                continue
            label = _clean_label(str(column))
            if _is_number(cell):
                unit = _ratio_unit(label, [cell])
                formatted = format_number(cell, unit)
                kind = "comparison" if _COMPARISON_HINT.search(label) else "value"
            else:
                unit, formatted, kind = None, _clip(str(cell), 60), "value"
            if len(self.facts) >= MAX_FACTS_PER_SECTION:
                self._omitted["facts"] += 1
                continue
            self.facts.append(EvidenceFact(
                key=_unique(_slug(label, "valor"), self._fact_keys), label=_clip(label, 200), value=cell,
                formatted_value=formatted, unit=unit, kind=kind))

    # ── several rows -> table + series ───────────────────────────────────────────────────
    def add_rows(self, rows: list[dict[str, Any]], total_rows: int) -> None:
        columns = list(dict.fromkeys(str(column) for row in rows for column in row))
        if not columns:
            return
        kept = columns[:MAX_TABLE_COLUMNS]
        if len(columns) > len(kept):
            self.truncations.append(f"table_columns: {len(columns) - len(kept)} omitted")
        numeric = {c for c in columns if any(_is_number(r.get(c)) for r in rows)
                   and all(r.get(c) is None or _is_number(r.get(c)) for r in rows)}
        labels = {c: _clean_label(c) for c in columns}
        self._add_table(rows, kept, numeric, labels, total_rows)
        period = _year_month_labels(columns, labels, rows)
        if period is None:
            period = next((((c,), labels[c], found) for c in columns
                           if (found := _period_labels(labels[c], [r.get(c) for r in rows])) is not None), None)
        if period is not None:
            label_columns, label_name, row_labels = _with_other_dimensions(period, columns, numeric, labels, rows)
        else:
            text_columns = [c for c in columns if c not in numeric]
            if not text_columns:
                return
            label_columns, label_name = (text_columns[0],), labels[text_columns[0]]
            row_labels = [_text_label(r.get(text_columns[0])) for r in rows]
        candidates = [(rows, row_labels, label_name, column, labels, total_rows)
                      for column in columns if column in numeric and column not in label_columns]
        if candidates:
            self._series_candidates.append(candidates)

    def _select_series(self) -> None:
        """Fill the series slots round-robin across results (the 1st column of each, then the 2nd...).

        First-come allocation let one wide result (six USD columns) take every slot and left the next breakdown
        (the same per-branch view in ARS) with none. Selection is fair; the kept series stay in result/column order.
        """
        sizes = [len(candidates) for candidates in self._series_candidates]
        chosen: list[tuple[int, int]] = []
        depth = 0
        while len(chosen) < MAX_SERIES_PER_SECTION and any(depth < size for size in sizes):
            for result_index, size in enumerate(sizes):
                if depth < size and len(chosen) < MAX_SERIES_PER_SECTION:
                    chosen.append((result_index, depth))
            depth += 1
        for result_index, column_index in sorted(chosen):
            self._add_series(*self._series_candidates[result_index][column_index])
        self._omitted["series"] += sum(len(c) for c in self._series_candidates) - len(chosen)

    def _add_table(self, rows, kept, numeric, labels, total_rows) -> None:
        if len(self.tables) >= MAX_TABLES_PER_SECTION:
            self._omitted["tables"] += 1
            return
        used: set[str] = set()
        keys = {c: _unique(_slug(labels[c], "col", 30), used) for c in kept}
        shown = rows[:MAX_ROWS_PER_TABLE]
        truncated = total_rows > len(shown)
        if truncated:
            self.truncations.append(f"table_rows: {len(shown)} of {total_rows}")
        table_key = _unique(f"t{len(self.tables) + 1}", self._table_keys)
        self.tables.append(EvidenceTable(
            key=table_key, title=_clip(", ".join(labels[c] for c in kept[:3]), 200),
            columns=[EvidenceColumn(key=keys[c], label=_clip(labels[c], 200),
                                    kind="number" if c in numeric else "text") for c in kept],
            rows=[{keys[c]: _cell(r.get(c)) for c in kept} for r in shown],
            total_rows=total_rows, truncated=truncated))

    def _add_series(self, rows, row_labels, label_name, value_column, labels, total_rows) -> None:
        if len(self.series) >= MAX_SERIES_PER_SECTION:
            self._omitted["series"] += 1
            return
        values = [r.get(value_column) for r in rows if _is_number(r.get(value_column))]
        unit = _ratio_unit(labels[value_column], values)
        items = [
            EvidenceSeriesItem(label=_clip(row_label, 200),
                               value=r[value_column], formatted_value=format_number(r[value_column], unit))
            for r, row_label in zip(rows, row_labels) if _is_number(r.get(value_column))]
        if not items:
            return
        shown = items[:MAX_ITEMS_PER_SERIES]
        # Lost either to our cap or upstream (the analytics tool returned fewer rows than the query had).
        truncated = len(items) > len(shown) or total_rows > len(rows)
        if truncated:
            self.truncations.append(f"series_items: {len(shown)} of {total_rows}")
        key = _unique(f"{_slug(labels[value_column], 'valor', 24)}_by_{_slug(label_name, 'item', 24)}",
                      self._series_keys)
        self.series.append(EvidenceSeries(
            key=key, title=_clip(f"{labels[value_column]} por {label_name}", 200),
            label_field=_clip(label_name, 200), value_field=_clip(labels[value_column], 200), unit=unit,
            items=shown, total_items=max(total_rows, len(items)), truncated=truncated))

    def build(self, results_used: int, rows_seen: int) -> ReportEvidence | None:
        self._select_series()
        for name, count in self._omitted.items():
            if count:
                self.truncations.append(f"{name}: {count} omitted by limit")
        if not (self.facts or self.series or self.tables):
            return None
        return ReportEvidence(
            facts=self.facts, series=self.series, tables=self.tables,
            provenance=EvidenceProvenance(results_used=results_used, rows_seen=rows_seen,
                                          truncations=self.truncations[:20]))


def extract_evidence(dax_results: Iterable[dict[str, Any]] | None) -> ReportEvidence | None:
    """Reduce captured DAX results to ``ReportEvidence``; ``None`` when there is nothing structured to keep."""
    builder = _Builder()
    used = seen = 0
    for result in dax_results or ():
        rows = [row for row in (result.get("rows") if isinstance(result, dict) else None) or ()
                if isinstance(row, dict) and row]
        if not rows:
            continue
        total = result.get("total_rows") if isinstance(result.get("total_rows"), int) else len(rows)
        used += 1
        seen += max(total, len(rows))
        if result.get("truncated"):
            builder.truncations.append(f"dax_rows: {len(rows)} of {total} returned by the analytics tool")
        if len(rows) == 1:
            builder.add_single_row(rows[0])
        else:
            builder.add_rows(rows, max(total, len(rows)))
    return builder.build(used, seen)


def is_comparison_label(label: str) -> bool:
    """Whether a column / series label reads as a variation (its sign is meaningful). Same rule as ``kind``."""
    return bool(_COMPARISON_HINT.search(label or ""))
