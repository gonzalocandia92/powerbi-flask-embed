"""KLARA implementation of the consumer-agnostic analytics boundary."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
import requests
from sqlalchemy.exc import DisconnectionError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import db
from app.models import Report
from app.services import agent_prompts, ai_billing, model_catalog
from app.services.agent_core import build_runtime_settings
from app.services.chat_credentials import resolve_powerbi_env_for_report
from app.services.klara_execution import ExecutionContext, KlaraExecutionService, skipped_components
from app.services.llm import LiteLLMRuntime
from app.services.llm.contracts import ModelConfig
from app.services.semantic_notes import normalize_semantic_notes
from app.services.skill_router import normalize_pinned_skill_keys
from app.services.observability import hash_identifier
from app.utils.powerbi import clear_last_dataset_source, get_current_dataset_id, last_dataset_source

from .contracts import (
    AnalyticsBillingLimitExceededError,
    AnalyticsConfigurationError,
    AnalyticsFailure,
    AnalyticsModelError,
    AnalyticsReportNotFoundError,
    AnalyticsRequest,
    AnalyticsResult,
    AnalyticsUnavailableError,
    PreparedAnalyticsExecution,
)


MAX_REQUIRED_SKILLS = 10


def _is_unreachable(exc: SQLAlchemyError) -> bool:
    """The database did not answer (no free slot, refused or dropped connection, pool timeout): transient.

    Any other SQL error (a bad query, a constraint) is a real defect and stays a configuration error.
    """
    return isinstance(exc, (OperationalError, DisconnectionError, PoolTimeoutError)) or bool(
        getattr(exc, "connection_invalidated", False))


class KlaraAnalyticsEngine:
    """Prepare report context and delegate analytical work to KLARA."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        runtime=None,
        execution_service=None,
    ):
        self.config = dict(config)
        self._prepare_token = object()
        self.runtime = runtime or LiteLLMRuntime(cost_resolver=ai_billing.generation_cost_details)
        self.execution_service = execution_service or KlaraExecutionService(runtime=self.runtime)

    @staticmethod
    def _validate_request(request: AnalyticsRequest) -> None:
        if not isinstance(request, AnalyticsRequest):
            raise AnalyticsConfigurationError("request must be an AnalyticsRequest")
        if isinstance(request.report_id, bool) or not isinstance(request.report_id, int) or request.report_id <= 0:
            raise AnalyticsConfigurationError("report_id must be a positive Report.id")
        if not isinstance(request.question, str) or not request.question.strip():
            raise AnalyticsConfigurationError("question cannot be empty")
        if not isinstance(request.history, list):
            raise AnalyticsConfigurationError("history must be a list")
        if not isinstance(request.trace_context, dict):
            raise AnalyticsConfigurationError("trace_context must be a dictionary")
        keys = request.required_skill_keys
        if not isinstance(keys, (list, tuple)) or len(keys) > MAX_REQUIRED_SKILLS or any(
            not isinstance(key, str) or not key.strip() or len(key) > 120 for key in keys
        ):
            raise AnalyticsConfigurationError(
                f"required_skill_keys must be a list of up to {MAX_REQUIRED_SKILLS} non-empty skill keys"
            )
        if request.service_tier is not None and (
            not isinstance(request.service_tier, str) or not request.service_tier.strip()
        ):
            raise AnalyticsConfigurationError("service_tier must be a non-empty string")

    @staticmethod
    def _map_failure(payload: dict[str, Any]) -> AnalyticsFailure | None:
        """Failures without explicit agent classification are NOT retryable (when in doubt, no retry)."""
        if not payload.get("had_error"):
            return None
        raw = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
        status = raw.get("http_status")
        return AnalyticsFailure(
            reason=raw.get("reason") or payload.get("failure_reason"),
            scope=raw.get("scope") or payload.get("failure_scope"),
            retryable=raw.get("retryable") is True,
            provider=raw.get("provider"),
            http_status=status if isinstance(status, int) and not isinstance(status, bool) else None,
            provider_error_code=raw.get("provider_error_code"),
        )

    @staticmethod
    def _map_result(request: AnalyticsRequest, payload: dict[str, Any]) -> AnalyticsResult:
        """Explicitly translate the agent payload into the public result contract."""
        return AnalyticsResult(
            answer=str(payload.get("answer") or ""),
            report_id=request.report_id,
            tool_rounds=int(payload.get("tool_rounds") or 0),
            tools_called=list(payload.get("tools_called") or []),
            dax_query=payload.get("dax_query"),
            dax_results=[item for item in payload.get("dax_results") or [] if isinstance(item, dict)],
            model_key=payload.get("model_key"),
            model=payload.get("model"),
            provider=payload.get("provider"),
            gateway=payload.get("gateway"),
            service_tier=payload.get("service_tier"),
            actual_model=payload.get("actual_model"),
            input_tokens=payload.get("input_tokens"),
            output_tokens=payload.get("output_tokens"),
            ai_usage_events=list(payload.get("ai_usage_events") or []),
            had_error=bool(payload.get("had_error")),
            error_message=payload.get("error_message"),
            failure_reason=payload.get("failure_reason"),
            recovered_errors=list(payload.get("recovered_errors") or []),
            failure=KlaraAnalyticsEngine._map_failure(payload),
            route_metadata_json=payload.get("route_metadata_json"),
            route_validation_warnings=list(payload.get("route_validation_warnings") or []),
            semantic_notes=normalize_semantic_notes(payload.get("semantic_notes")),
            latency_by_component_ms=dict(payload.get("latency_by_component_ms") or {}),
            trace_id=payload.get("trace_id"),
            execution_metadata=dict(payload.get("execution_metadata") or {}),
            model_metadata=dict(payload.get("model_metadata") or {}),
            complexity_assessment=dict(payload.get("complexity_assessment") or {}),
        )

    def _prepare_sync(self, request: AnalyticsRequest) -> PreparedAnalyticsExecution:
        """Resolve network and database backed context off the event loop."""
        try:
            return self._resolve_context(request)
        except SQLAlchemyError:
            # Leave the session usable: a retry of this preparation (same scope) must not inherit the failure.
            try:
                db.session.rollback()
            except SQLAlchemyError:
                pass
            raise

    def _resolve_context(self, request: AnalyticsRequest) -> PreparedAnalyticsExecution:
        report = db.session.get(Report, request.report_id)
        if report is None:
            raise AnalyticsReportNotFoundError(f"Report not found: {request.report_id}")

        clear_last_dataset_source()
        try:
            dataset_id = get_current_dataset_id(report)
        except (requests.RequestException, RuntimeError, KeyError) as exc:
            raise AnalyticsConfigurationError("Power BI dataset could not be resolved") from exc
        if not dataset_id:
            raise AnalyticsConfigurationError("Power BI dataset could not be resolved")
        dataset_source = last_dataset_source() or "unknown"
        try:
            credentials = resolve_powerbi_env_for_report(report)
        except RuntimeError as exc:
            raise AnalyticsConfigurationError(str(exc)) from exc
        # Effective identity of this execution, for audit only (hashed; never sent to clients).
        identity = {
            "workspacehash": hash_identifier(credentials.get("WORKSPACE_ID"), prefix="workspace"),
            "credentialref": hash_identifier(str(report.usuario_pbi_id), prefix="pbiuser"),
            "datasetsource": dataset_source,
        }
        try:
            settings = build_runtime_settings(self.config)
        except (TypeError, ValueError) as exc:
            raise AnalyticsConfigurationError(str(exc)) from exc
        try:
            billing_context = ai_billing.resolve_report_billing_context(report)
        except ai_billing.BillingConfigurationError as exc:
            raise AnalyticsConfigurationError(str(exc)) from exc
        instructions = agent_prompts.resolve_agent_prompt_instructions(report)

        try:
            model_roles = request.role_configuration
            if model_roles is None:
                model_roles = model_catalog.build_execution_resolver(
                    settings,
                    report_id=report.id,
                    empresa_id=billing_context.empresa_id,
                    model_key=request.model_key,
                    config=self.config,
                )
            if request.service_tier is not None:
                model_roles = model_catalog.with_main_service_tier(
                    model_roles, request.service_tier,
                    report_id=report.id, empresa_id=billing_context.empresa_id,
                )
        except model_catalog.ModelSelectionError as exc:
            raise AnalyticsModelError(str(exc)) from exc

        try:
            skipped = skipped_components(request.required_skill_keys)
            # Only pass the plan when something is skipped: default calls stay unchanged.
            ai_billing.validate_execution_pricing(
                report, settings, model_roles, **({"skipped_components": skipped} if skipped else {}))
        except ai_billing.BillingLimitExceeded as exc:
            raise AnalyticsBillingLimitExceededError(str(exc)) from exc
        except ai_billing.BillingConfigurationError as exc:
            raise AnalyticsConfigurationError(str(exc)) from exc
        except ValueError as exc:
            raise AnalyticsConfigurationError(str(exc)) from exc

        if request.model_key is not None:
            try:
                main = model_roles.resolve(
                    "main_agent", report_id=report.id, empresa_id=billing_context.empresa_id,
                )
            except model_catalog.ModelSelectionError as exc:
                raise AnalyticsModelError(str(exc)) from exc
            if main.model_key != request.model_key:
                raise AnalyticsModelError("The requested model does not match the effective main model")
            if isinstance(main, ModelConfig) and main.family_key and not main.api_key:
                raise AnalyticsModelError("The requested model has no configured credential")

        context = ExecutionContext(
            user_message=request.question.strip(),
            dataset_id=dataset_id,
            settings=settings,
            history=list(request.history),
            source=request.source,
            report_id=report.id,
            report_name=report.name,
            empresa_id=billing_context.empresa_id,
            conversation_id=request.execution_id,
            powerbi_credentials=credentials,
            custom_instructions=instructions,
            schema_retrieval_prompt=report.schema_retrieval_prompt,
            schema_table_context_limit=report.schema_table_context_limit,
            schema_measure_context_limit=report.schema_measure_context_limit,
            requested_model_key=request.model_key,
            role_configuration=model_roles,
            cache_policy=request.cache_policy,
            service_tier=request.service_tier,
            billing_context=billing_context,
            trace_context=dict(request.trace_context),
            required_skill_keys=normalize_pinned_skill_keys(request.required_skill_keys),
            identity=identity,
        )
        return PreparedAnalyticsExecution(
            request=replace(
                request,
                history=list(request.history),
                trace_context=dict(request.trace_context),
            ),
            context=context,
            owner=self._prepare_token,
        )

    async def prepare(self, request: AnalyticsRequest) -> PreparedAnalyticsExecution:
        self._validate_request(request)
        try:
            return await asyncio.to_thread(self._prepare_sync, request)
        except SQLAlchemyError as exc:
            if _is_unreachable(exc):
                raise AnalyticsUnavailableError("Analytical context database is unavailable") from exc
            raise AnalyticsConfigurationError("Analytical context database query failed") from exc

    async def execute_prepared(
        self,
        prepared: PreparedAnalyticsExecution,
        *,
        history: list[dict[str, Any]] | None = None,
        execution_id: str | None = None,
        trace_context: dict[str, Any] | None = None,
    ) -> AnalyticsResult:
        if not isinstance(prepared, PreparedAnalyticsExecution) or prepared.owner is not self._prepare_token:
            raise AnalyticsConfigurationError("prepared execution is invalid")
        if history is not None and not isinstance(history, list):
            raise AnalyticsConfigurationError("history must be a list")
        if trace_context is not None and not isinstance(trace_context, dict):
            raise AnalyticsConfigurationError("trace_context must be a dictionary")
        context = replace(
            prepared.context,
            history=list(history) if history is not None else list(prepared.request.history),
            conversation_id=execution_id if execution_id is not None else prepared.request.execution_id,
            trace_context=dict(trace_context) if trace_context is not None else dict(prepared.request.trace_context),
        )
        turn = await self.execution_service.execute(context)
        return self._map_result(prepared.request, turn.to_dict())

    async def execute(self, request: AnalyticsRequest) -> AnalyticsResult:
        prepared = await self.prepare(request)
        return await self.execute_prepared(prepared)


def build_analytics_engine(config: dict[str, Any], *, runtime=None) -> KlaraAnalyticsEngine:
    return KlaraAnalyticsEngine(config=config, runtime=runtime)
