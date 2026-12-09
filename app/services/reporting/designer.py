"""ReportDesigner: lays out a validated ``FinalReportV131`` with a design system (``ai-html-v1``).

The designer only PRESENTS. It never sees DAX, evidence, credentials or the writer's input; it receives the
reference listing of a report that is already written and verified, and returns a ``layout-v1`` fragment that
``LayoutValidator`` checks and ``LayoutExpander`` turns into the final document. Values and prose come from the
report, never from the model.

It composes the pieces the writers use (``LLMRuntime``, ``WriterAttempt``, Langfuse observation, one repair retry)
instead of inheriting from ``LLMStructuredReportWriter``: the writer loop is bound to ``ComposedReportInput`` and
JSON output, and the designer is bound to neither. The model is injected (``designer_factory`` resolves the
``report_designer`` role); this module names no provider.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Protocol

from app.services.llm import LLMError, LLMMessage, LLMRequest, ModelConfig
from app.services.llm.contracts import CachePolicy, CacheScope, LLMResponse
from app.services.observability import start_observation

from .ai_layout import (
    LAYOUT_CONTRACT, LayoutAuditError, LayoutExpander, LayoutExpansionError, LayoutValidationError, LayoutValidator,
    ReferenceCatalog, ValidatedLayout,
)
from .ai_layout.prompt import (
    DESIGNER_PROMPT_VERSION, build_repair_message, build_system_prompt, build_user_message, extract_fragment,
)
from .design_systems import DesignSystem
from .final_report_v131 import FinalReportV131
from .versions import HTML_RENDERER_AI_V1
from .writer import WriterAttempt

LOG = logging.getLogger(__name__)

DESIGNER_COMPONENT = "report_designer"
DESIGNER_ROLE = "report_designer"
DESIGNER_STAGE = "design"
AI_HTML_RENDERER_VERSION = HTML_RENDERER_AI_V1
DEFAULT_TIMEOUT_MS = 120_000
MAX_REPAIR_RETRIES = 1
MAX_REPAIR_ECHO_CHARS = 60_000

# One provider call of the designer. Same record as the writers' so billing/diagnostics hooks are shared.
DesignerAttempt = WriterAttempt
DesignerAttemptHook = Callable[[DesignerAttempt], Awaitable[None] | None]


# --------------------------------------------------------------------------- errors
class ReportDesignerError(Exception):
    """Base class; ``code`` is a stable identifier. Every designer failure falls back to the standard HTML (never breaks a run)."""
    code = "report_designer_error"


class ReportDesignerConfigurationError(ReportDesignerError):
    code = "report_designer_not_configured"


class ReportDesignerBillingLimitError(ReportDesignerError):
    code = "report_designer_billing_limit_exceeded"


class ReportDesignerExecutionError(ReportDesignerError):
    code = "report_designer_execution_failed"


class ReportDesignerTimeoutError(ReportDesignerExecutionError):
    code = "report_designer_timeout"


class ReportDesignerInvalidOutputError(ReportDesignerError):
    code = "report_designer_invalid_output"

    def __init__(self, message: str, *, errors: list[str] | None = None):
        super().__init__(message)
        self.errors = list(errors or [])


# --------------------------------------------------------------------------- result
@dataclass(frozen=True)
class DesignOutcome:
    """A validated layout and the document it expands to, with what is needed to trace and re-expand it."""
    layout_html: str              # the raw fragment that passed validation (persisted: re-expandable)
    layout: ValidatedLayout
    html: str                     # the final document
    design_system: dict[str, str]  # id, version, sha256
    attempts: list[dict[str, Any]] = field(default_factory=list)
    layout_contract: str = LAYOUT_CONTRACT
    prompt_version: str = DESIGNER_PROMPT_VERSION
    renderer_version: str = AI_HTML_RENDERER_VERSION

    def metadata(self) -> dict[str, Any]:
        return {"renderer_version": self.renderer_version, "layout_contract": self.layout_contract,
                "designer_prompt_version": self.prompt_version, "design_system": dict(self.design_system),
                "attempts": list(self.attempts)}


class ReportDesigner(Protocol):
    """Async designer interface. Implementations raise ``ReportDesignerError`` on failure."""

    async def design(self, report: FinalReportV131, design_system: DesignSystem, *, report_run_id: str,
                     on_attempt: DesignerAttemptHook | None = None) -> DesignOutcome: ...


def expand_layout(design_system: DesignSystem, report: FinalReportV131, fragment: str,
                  attempts: list[dict[str, Any]] | None = None) -> DesignOutcome:
    """Validate and expand ``fragment`` deterministically (also used to re-expand a persisted layout).

    Raises ``LayoutValidationError`` when the fragment breaks the contract, and ``ReportDesignerExecutionError``
    when a VALID layout cannot be expanded or audited (a server-side defect, not something a repair can fix).
    """
    layout = LayoutValidator(design_system).validate(fragment, ReferenceCatalog.from_report(report))
    try:
        html = LayoutExpander(design_system).expand(layout, title=report.title)
    except (LayoutExpansionError, LayoutAuditError) as exc:
        LOG.error("Valid layout could not be expanded with %s: %s", design_system.ref, exc)
        raise ReportDesignerExecutionError(f"El diseño validado no se pudo expandir: {exc}") from exc
    return DesignOutcome(layout_html=fragment, layout=layout, html=html,
                         design_system=design_system.provenance(), attempts=list(attempts or []))


class LLMReportDesigner:
    """Provider-neutral over ``LLMRuntime``. The system prompt is the design system's stable prefix (cached)."""

    prompt_version = DESIGNER_PROMPT_VERSION

    def __init__(self, runtime, model: ModelConfig, *, cache_scope: CacheScope | None = None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS):
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        self.runtime = runtime
        self.model = model
        self.cache = CachePolicy(scope=cache_scope) if cache_scope is not None else CachePolicy()
        self.timeout_ms = timeout_ms
        self._system_prompts: dict[str, str] = {}

    def system_prompt(self, design_system: DesignSystem) -> str:
        key = f"{design_system.ref}@{design_system.sha256}"
        if key not in self._system_prompts:
            self._system_prompts[key] = build_system_prompt(design_system)
        return self._system_prompts[key]

    def _request(self, design_system: DesignSystem, messages: list[LLMMessage]) -> LLMRequest:
        return LLMRequest(
            model=self.model, instructions=[{"text": self.system_prompt(design_system), "cache_boundary": True}],
            messages=messages, cache=self.cache, operation="report-designer")

    async def _generate(self, design_system: DesignSystem, messages: list[LLMMessage]) -> tuple[LLMResponse, int]:
        started = time.monotonic()
        try:
            response = await asyncio.wait_for(self.runtime.generate(self._request(design_system, messages)),
                                              timeout=self.timeout_ms / 1000)
        except asyncio.TimeoutError as exc:
            raise ReportDesignerTimeoutError(
                f"El modelo diseñador no respondió en {self.timeout_ms} ms.") from exc
        except LLMError as exc:
            raise ReportDesignerExecutionError(f"El modelo diseñador falló ({exc.kind}).") from exc
        except Exception as exc:
            LOG.exception("Report designer provider call failed")
            raise ReportDesignerExecutionError("El modelo diseñador falló de forma inesperada.") from exc
        return response, round((time.monotonic() - started) * 1000)

    async def design(self, report: FinalReportV131, design_system: DesignSystem, *, report_run_id: str,
                     on_attempt: DesignerAttemptHook | None = None) -> DesignOutcome:
        catalog = ReferenceCatalog.from_report(report)
        messages = [LLMMessage("user", build_user_message(catalog, design_system.manifest.column_limits))]
        summaries: list[dict[str, Any]] = []
        errors: list[str] = []
        with _observation(report_run_id, design_system):
            for attempt in range(1, MAX_REPAIR_RETRIES + 2):
                repair = attempt > 1
                response, latency_ms = await self._generate(design_system, messages)
                fragment = extract_fragment(response.text)
                outcome, errors = None, []
                try:
                    outcome = expand_layout(design_system, report, fragment)
                except LayoutValidationError as exc:
                    errors = list(exc.errors)
                info = DesignerAttempt(
                    attempt=attempt, repair=repair, valid=outcome is not None, model=self.model, response=response,
                    latency_ms=latency_ms, validation_errors=list(errors),
                    usage_event=_usage_event(self.model, response, report_run_id=report_run_id, attempt=attempt,
                                             repair=repair, valid=outcome is not None, latency_ms=latency_ms,
                                             design_system=design_system, prompt_version=self.prompt_version))
                summaries.append(info.summary())
                if on_attempt is not None:
                    hooked = on_attempt(info)
                    if inspect.isawaitable(hooked):
                        await hooked
                if outcome is not None:
                    return replace(outcome, attempts=summaries)
                # One repair retry: the invalid layout plus only the contract errors.
                messages = [messages[0], LLMMessage("assistant", (response.text or "")[:MAX_REPAIR_ECHO_CHARS]),
                            LLMMessage("user", build_repair_message(errors))]
        raise ReportDesignerInvalidOutputError(
            "El diseñador no produjo un layout válido tras el reintento de reparación.", errors=errors)


class FakeReportDesigner:
    """Test double: returns fixed fragments in order (the last one repeats) through the real validator/expander."""

    def __init__(self, *fragments: str, error: ReportDesignerError | None = None):
        if not fragments and error is None:
            raise ValueError("FakeReportDesigner needs at least one fragment or an error")
        self.fragments = list(fragments)
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def design(self, report: FinalReportV131, design_system: DesignSystem, *, report_run_id: str,
                     on_attempt: DesignerAttemptHook | None = None) -> DesignOutcome:
        self.calls.append({"report_run_id": report_run_id, "design_system": design_system.ref})
        if self.error is not None:
            raise self.error
        errors: list[str] = []
        for fragment in self.fragments[:MAX_REPAIR_RETRIES + 1]:
            try:
                return expand_layout(design_system, report, fragment)
            except LayoutValidationError as exc:
                errors = list(exc.errors)
        raise ReportDesignerInvalidOutputError("Layout inválido (fake).", errors=errors)


def _observation(report_run_id: str, design_system: DesignSystem):
    try:
        return start_observation(
            name="report-designer", as_type="span",
            metadata={"report_run_id": report_run_id, "report_stage": DESIGNER_STAGE,
                      "component": DESIGNER_COMPONENT, "design_system": design_system.ref})
    except Exception:  # tracing is never allowed to break designing
        LOG.warning("Langfuse observation could not be started for report designer", exc_info=True)
        return nullcontext(None)


def _usage_event(model: ModelConfig, response: LLMResponse, *, report_run_id: str, attempt: int, repair: bool,
                 valid: bool, latency_ms: int | None, design_system: DesignSystem,
                 prompt_version: str = DESIGNER_PROMPT_VERSION) -> dict[str, Any]:
    ledger = response.usage.ledger_fields()
    return {
        "provider": model.provider, "model": model.physical_model, "event_type": "generation",
        "source_type": DESIGNER_COMPONENT, "trigger_type": "report_run",
        "operation_name": "repair-report-layout" if repair else "design-report-layout",
        "status": "success",
        "input_tokens": ledger["input_tokens"], "output_tokens": ledger["output_tokens"],
        "total_tokens": ledger["input_tokens"] + ledger["output_tokens"],
        "cache_write_tokens": ledger["cache_write_tokens"], "cache_read_tokens": ledger["cache_read_tokens"],
        "metadata_json": {
            "component": DESIGNER_COMPONENT, "report_stage": DESIGNER_STAGE,
            "report_run_id": report_run_id, "repair_retry": repair, "attempt": attempt,
            "latency_ms": latency_ms, "output_valid": valid,
            "layout_contract": LAYOUT_CONTRACT, "designer_prompt_version": prompt_version,
            "design_system": design_system.provenance(),
            "normalized_usage": response.usage.metadata(), **model.metadata(),
            "actual_model": response.model, "actual_service_tier": response.actual_service_tier,
            "pricing_quote": response.pricing_quote, **response.thinking_decision,
        },
    }
