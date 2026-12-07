"""``layout-v1``: the contract between the AI designer and the report (catalog, parser, validator, expander).

    catalog  = ReferenceCatalog.from_report(final_report)          # what can be placed, what must be
    layout   = LayoutValidator(design_system).validate(fragment, catalog)   # LayoutValidationError -> repair
    html     = LayoutExpander(design_system).expand(layout, title=final_report.title)

Pure: no Flask, no DB, no LLM. The model writes ``fragment``; everything else is deterministic.
"""
from .audit import LayoutAuditError, audit_body
from .catalog import ALL_ATTENTION, TAG_KINDS, CatalogEntry, ReferenceCatalog
from .expander import LayoutExpander, LayoutExpansionError
from .parser import LayoutParseError, parse_layout
from .validator import LayoutValidationError, LayoutValidator, ValidatedLayout

LAYOUT_CONTRACT = "layout-v1"


def render_layout(design_system, report, fragment: str) -> str:
    """Validate ``fragment`` against ``report`` and expand it. Raises ``LayoutValidationError``."""
    layout = LayoutValidator(design_system).validate(fragment, ReferenceCatalog.from_report(report))
    return LayoutExpander(design_system).expand(layout, title=report.title)


__all__ = [
    "ALL_ATTENTION", "LAYOUT_CONTRACT", "TAG_KINDS", "CatalogEntry", "LayoutAuditError", "LayoutExpander",
    "LayoutExpansionError", "LayoutParseError", "LayoutValidationError", "LayoutValidator", "ReferenceCatalog",
    "ValidatedLayout", "audit_body", "parse_layout", "render_layout",
]
