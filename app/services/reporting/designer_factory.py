"""Resolve the ``report_designer`` model role into a ready ``LLMReportDesigner``.

Same preflight as the other reporting roles (``writer_factory``, ``structure_factory``): model selection through the
persisted catalog (report > empresa > global), credential, family profile, pricing coverage and the report's
billing limit. Nothing here names a provider or a physical model. Every failure is a ``ReportDesignerError``: the
caller presents the standard HTML instead, so an unassigned or broken designer never blocks a report.
"""
from __future__ import annotations

import os
from typing import Any

from app import db
from app.models import Report
from app.services import ai_billing, model_catalog
from app.services.agent_core import build_runtime_settings
from app.services.llm import LiteLLMRuntime
from app.services.llm.contracts import report_cache_scope
from app.services.llm.profiles import PROFILES

from .designer import (
    DEFAULT_TIMEOUT_MS, DESIGNER_ROLE, LLMReportDesigner, ReportDesignerBillingLimitError,
    ReportDesignerConfigurationError,
)

TIMEOUT_ENV = "REPORT_DESIGNER_TIMEOUT_MS"


def designer_timeout_ms(config: dict[str, Any] | None = None) -> int:
    """``REPORT_DESIGNER_TIMEOUT_MS`` from the app config or the environment; invalid values use the default."""
    raw = (config or {}).get(TIMEOUT_ENV) or os.getenv(TIMEOUT_ENV)
    try:
        value = int(raw) if raw not in (None, "") else DEFAULT_TIMEOUT_MS
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MS
    return value if value > 0 else DEFAULT_TIMEOUT_MS


def resolve_report_designer(config: dict[str, Any], report_id: int, *, runtime=None) -> LLMReportDesigner:
    """Preflight and build the designer for ``report_id`` (synchronous: touches the DB)."""
    report = db.session.get(Report, report_id)
    if report is None:
        raise ReportDesignerConfigurationError(f"Report no encontrado: {report_id}")
    try:
        settings = build_runtime_settings(dict(config))
        billing_context = ai_billing.resolve_report_billing_context(report)
        resolver = model_catalog.build_catalog_resolver(
            settings, report_id=report.id, empresa_id=billing_context.empresa_id, config=dict(config))
        component = resolver.component(DESIGNER_ROLE, report_id=report.id, empresa_id=billing_context.empresa_id)
    except (TypeError, ValueError, ai_billing.BillingConfigurationError) as exc:
        raise ReportDesignerConfigurationError(str(exc)) from exc
    model = component.model
    if component.strategy != "model" or model is None:
        raise ReportDesignerConfigurationError(
            "El rol report_designer no tiene un modelo asignado. Asignalo en Administración > Modelos de IA > "
            "Componentes (opcional: sin asignar, el informe se presenta con el diseño estándar).")
    if not model.api_key:
        raise ReportDesignerConfigurationError("El modelo del rol report_designer no tiene credencial configurada.")
    try:
        profile = PROFILES.get(model.family_key) if model.family_key else None
        if profile is not None:
            profile.validate(model)
        ai_billing.validate_pricing_coverage(model)
    except (ai_billing.BillingConfigurationError, ValueError) as exc:
        raise ReportDesignerConfigurationError(f"El modelo report_designer no puede ejecutarse: {exc}") from exc
    try:
        ai_billing.enforce_limit_for_report(report)
    except ai_billing.BillingLimitExceeded as exc:
        raise ReportDesignerBillingLimitError(str(exc)) from exc
    runtime = runtime or LiteLLMRuntime(cost_resolver=ai_billing.generation_cost_details)
    return LLMReportDesigner(runtime, model, cache_scope=report_cache_scope(billing_context.empresa_id, report.id),
                             timeout_ms=designer_timeout_ms(config))
