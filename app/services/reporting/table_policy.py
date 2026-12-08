"""How long a table the 1.3.x structured writer may write (``REPORT_TABLE_MAX_ROWS``).

A table with many rows (a 13-month series, a long ranking) reads badly in an executive report: the same evidence
reads better as a chart (``bar_chart`` over the record's series; in 1.3.2 ``columns`` or ``line`` for a time series)
or as the top rows plus a "Resto" row. The structure cannot ask for that (it never speaks about presentation) and the
writer chooses its blocks freely, so the limit lives here, on the writer's side:

* the writer's system prompt states it (``prompt_rule``), so most outputs comply at the first attempt;
* the parse rejects a longer table (``errors``) and the repair message says what to write instead.

The limit is a number of body rows (the header is not a row). Unset -> ``DEFAULT_TABLE_MAX_ROWS``; ``0`` / ``off`` ->
no limit; an invalid value falls back to the default with a warning. Pure: no DB, no LLM.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Mapping

LOG = logging.getLogger(__name__)

TABLE_MAX_ROWS_SETTING = "REPORT_TABLE_MAX_ROWS"
# 10 keeps the usual executive tables (a P&L, a top 8 + "Resto" + total) and turns a monthly series into a chart.
DEFAULT_TABLE_MAX_ROWS = 10
_OFF_VALUES = frozenset({"0", "off", "none", "no"})


@dataclass(frozen=True)
class TablePolicy:
    max_rows: int | None = DEFAULT_TABLE_MAX_ROWS   # None: no limit

    def __post_init__(self) -> None:
        if self.max_rows is not None and (isinstance(self.max_rows, bool) or not isinstance(self.max_rows, int)
                                          or self.max_rows < 1):
            raise ValueError(f"max_rows must be a positive integer or None, got {self.max_rows!r}")

    @property
    def limited(self) -> bool:
        return self.max_rows is not None

    def prompt_rule(self) -> str:
        """The rule as the writer reads it (empty when there is no limit)."""
        if not self.limited:
            return ""
        return (f"TABLAS\n- Una table tiene como máximo {self.max_rows} filas (rows; el encabezado no cuenta). "
                "Una serie más larga no va en una tabla: si la evidencia trae la serie, mostrala como bar_chart con "
                "su series_ref (una evolución en el tiempo, p. ej. 13 meses, como el variant pensado para el tiempo "
                "si el schema lo tiene); si no, dejá sólo las filas principales y agrupá el resto en una fila "
                "«Resto», o contalo en texto.\n")

    def errors(self, report: Any) -> list[str]:
        """One error per section table longer than the limit, with the path the repair message needs."""
        if not self.limited:
            return []
        found: list[str] = []
        for index, item in enumerate(getattr(report, "items", ()) or ()):
            if getattr(item, "type", None) != "section":
                continue
            for slot in ("blocks", "secondary_blocks"):
                for position, block in enumerate(getattr(item, slot, ()) or ()):
                    if getattr(block, "type", None) != "table" or len(block.rows) <= self.max_rows:
                        continue
                    caption = f" «{block.caption}»" if block.caption else ""
                    found.append(
                        f"items[{index}].{slot}[{position}] (table{caption}): tiene {len(block.rows)} filas y el "
                        f"máximo es {self.max_rows}. Una serie larga no va en tabla: si la evidencia tiene la serie, "
                        "mostrala como bar_chart con series_ref (una evolución en el tiempo con el variant pensado "
                        "para el tiempo, si el schema lo tiene); si no, dejá sólo las filas principales y agrupá el "
                        "resto en una fila «Resto».")
        return found


# No limit: what a writer built by hand (tests, tools) gets unless it asks for one. The factory passes the configured one.
UNLIMITED = TablePolicy(None)


def table_policy_from(config: Mapping[str, Any] | None = None) -> TablePolicy:
    """The configured limit: app config first, then the environment; the default when unset or invalid."""
    raw = (config or {}).get(TABLE_MAX_ROWS_SETTING)
    if raw is None:
        raw = os.getenv(TABLE_MAX_ROWS_SETTING)
    value = str(raw).strip().lower() if raw is not None else ""
    if not value:
        return TablePolicy(DEFAULT_TABLE_MAX_ROWS)
    if value in _OFF_VALUES:
        return UNLIMITED
    try:
        rows = int(value)
        if rows < 1:
            raise ValueError
    except ValueError:
        LOG.warning("%s=%r is not a positive integer nor 'off'; using %s", TABLE_MAX_ROWS_SETTING, raw,
                    DEFAULT_TABLE_MAX_ROWS)
        return TablePolicy(DEFAULT_TABLE_MAX_ROWS)
    return TablePolicy(rows)
