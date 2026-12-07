"""How strictly the 1.3.1 writer's figures are checked against the evidence (``REPORT_FIGURE_CHECK``).

Three levels, from strictest to none:

* ``item``   — the original rule: a component may only use and cite the evidence the structure assigned to IT, and
  every number it writes must appear in that evidence.
* ``report`` — the same checks, but a component may use and cite the evidence of ANY successful analysis
  of the run. A section about costs can quote the expense ratio another question computed; a number that appears in
  no analysis at all is still rejected.
* ``off``    — (default) no figure checks: numbers the writer types, figures next to a reference, chart bars, table cells,
  trends and headline directions are taken as written. What stays is what the system needs to build the document:
  the item structure, references that resolve (the system fills their values from them) and markup safety.

The policy only changes what the VALIDATOR accepts; the writer's prompt and the composition are untouched. Unknown
values fall back to the default with a warning. Set ``item`` or ``report`` to turn the checks back on.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Mapping

from .composed_report import ComposedReportInput

LOG = logging.getLogger(__name__)

FIGURE_CHECK_SETTING = "REPORT_FIGURE_CHECK"
FIGURES_ITEM = "item"
FIGURES_REPORT = "report"
FIGURES_OFF = "off"
FIGURE_SCOPES = (FIGURES_ITEM, FIGURES_REPORT, FIGURES_OFF)
DEFAULT_FIGURE_SCOPE = FIGURES_OFF


@dataclass(frozen=True)
class FigurePolicy:
    scope: str = FIGURES_ITEM

    def __post_init__(self) -> None:
        if self.scope not in FIGURE_SCOPES:
            raise ValueError(f"figure check must be one of {FIGURE_SCOPES}, got {self.scope!r}")

    @property
    def checks_figures(self) -> bool:
        """Whether numbers, figure/ref agreement, chart bars, trends and directions are verified at all."""
        return self.scope != FIGURES_OFF

    def allowed_keys(self, composed: ComposedReportInput, index: int) -> set[str]:
        """Successful analyses component ``index`` may use and cite."""
        if self.scope == FIGURES_ITEM:
            return composed.item_ok_keys(index)
        return composed.item_ok_keys(index) | composed.keys_with_status("ok")

    def note_keys(self, composed: ComposedReportInput, index: int) -> set[str]:
        """Analyses a methodology note may mention (a failed one included, to say it was unavailable)."""
        if self.scope == FIGURES_ITEM:
            return set(composed.item_keys(index))
        return set(composed.item_keys(index)) | set(composed.evidence_by_key())


STRICT = FigurePolicy(FIGURES_ITEM)


def figure_policy_from(config: Mapping[str, Any] | None = None) -> FigurePolicy:
    """The configured policy: app config first, then the environment; ``off`` when unset or unknown."""
    raw = (config or {}).get(FIGURE_CHECK_SETTING)
    if raw is None:
        raw = os.getenv(FIGURE_CHECK_SETTING)
    value = (str(raw).strip().lower() if raw is not None else "") or DEFAULT_FIGURE_SCOPE
    if value not in FIGURE_SCOPES:
        LOG.warning("%s=%r is not one of %s; using %r", FIGURE_CHECK_SETTING, raw, FIGURE_SCOPES,
                    DEFAULT_FIGURE_SCOPE)
        value = DEFAULT_FIGURE_SCOPE
    return FigurePolicy(value)
