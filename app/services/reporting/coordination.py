"""CoordinationRunner: the ONLY place that wires ReportCoordinator + extra analyses together.

Kept apart from ``ReportPipeline`` so the pipeline stays a thin composer (see its
module docstring): this module owns the single allowed extra round
(``max_coordinator_rounds=1``, ``max_extra_analyses=2``), the fact that a
coordinator failure of any kind never invalidates the draft (V1.1 spec §18),
and turning an initial ``ReportDraft`` into an enriched one when the coordinator
asks for extra analyses (V1.1 spec §12).

``ReportPipeline`` composes this in only when the report's strategy is
"coordinated"; in "fixed" mode ``ReportPipeline`` never even imports a
coordinator, so a broken/unassigned ``report_coordinator`` role cannot affect a
fixed run (V1.1 spec §7/§17).
"""
from __future__ import annotations

import inspect
import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.services.analytics import AnalyticsExecutor

from .contracts import ReportDefinition, ReportDraft, ReportSection
from .coordinator import CoordinatorAttempt, CoordinatorError, ReportCoordinator, build_coordinator_input
from .progress import ReportProgress, notify_section
from .coordinator_contracts import MAX_EXTRA_ANALYSES, CoordinatorDecision
from .extra_analysis import run_analysis

LOG = logging.getLogger(__name__)

# Codes for failures that are not a ``CoordinatorError`` (those carry their own ``code``).
CODE_INVALID_INPUT = "report_coordinator_invalid_input"
CODE_UNEXPECTED = "report_coordinator_unexpected_error"

CoordinatorUsageRecorder = Callable[[str, dict[str, Any]], Awaitable[None] | None]
ExtraAnalysisUsageRecorder = Callable[[ReportSection], Awaitable[None] | None]
CoordinatorResolver = Callable[[], ReportCoordinator]
# Context in which the coordinator and each extra analysis run (the factory gives them their own DB session).
CoordinationScope = Callable[[], AbstractContextManager]


@dataclass
class CoordinationOutcome:
    """Everything the admin UI needs to show about one coordination round.

    ``draft`` is always usable by ``ReportWriter``: on any coordinator failure it
    is exactly the draft this runner was given (never partially mutated).
    """
    draft: ReportDraft
    ran: bool = False
    decision: CoordinatorDecision | None = None
    # {"code", "message"} when coordinator resolution or execution failed safely.
    coordinator_error: dict[str, Any] | None = None
    # One summary() dict per LLM call (initial + repair), same shape as writer_attempts.
    attempts: list[dict[str, Any]] = field(default_factory=list)
    extra_sections: list[ReportSection] = field(default_factory=list)
    extra_usage_record_failures: int = 0

    @property
    def enriched(self) -> bool:
        return bool(self.extra_sections)


class CoordinationRunner:
    """Runs at most one coordination round for a single ``ReportDraft``."""

    def __init__(
        self, resolve_coordinator: CoordinatorResolver, analytics: AnalyticsExecutor, *,
        record_coordinator_usage: CoordinatorUsageRecorder | None = None,
        record_extra_usage: ExtraAnalysisUsageRecorder | None = None,
        analysis_scope: CoordinationScope | None = None,
    ):
        self._resolve_coordinator = resolve_coordinator
        self.analytics = analytics
        self.record_coordinator_usage = record_coordinator_usage
        self.record_extra_usage = record_extra_usage
        # The coordinator and each extra analysis run inside this scope; progress is persisted outside it, in the
        # run's own context. Without it they share the run's DB session from other threads, and a dependency that
        # breaks that session (a failed flush it swallows) makes the run's next write fail: a coordination step
        # that is optional then fails the whole run (run c3458484, 2026-12-11).
        self.analysis_scope = analysis_scope

    def _scope(self) -> AbstractContextManager:
        return self.analysis_scope() if self.analysis_scope is not None else nullcontext()

    async def run(self, draft: ReportDraft, definition: ReportDefinition,
                  *, progress: ReportProgress | None = None) -> CoordinationOutcome:
        outcome = CoordinationOutcome(draft=draft)
        with self._scope():
            decision = await self._decide(draft, outcome)
        if decision is None or decision.action != "run_analysis" or not decision.analyses:
            return outcome

        analyses = decision.analyses[:MAX_EXTRA_ANALYSES]
        enriched_sections = list(draft.sections)
        for index, requested in enumerate(analyses, start=1):
            with self._scope():
                section = await run_analysis(
                    requested, definition=definition, analytics=self.analytics,
                    report_run_id=draft.report_run_id, section_key=f"extra_{index:03}",
                )
                await self._record_extra_usage(outcome, section)
            enriched_sections.append(section)
            outcome.extra_sections.append(section)
            await notify_section(progress, section)

        outcome.draft = ReportDraft(
            report_run_id=draft.report_run_id, report_id=draft.report_id, name=draft.name,
            analysis_model_key=draft.analysis_model_key, analysis_service_tier=draft.analysis_service_tier,
            sections=enriched_sections,
        )
        return outcome

    async def _decide(self, draft: ReportDraft, outcome: CoordinationOutcome) -> CoordinatorDecision | None:
        """Resolve and run the coordinator; ``None`` (with ``outcome.coordinator_error``) on any failure."""
        try:
            coordinator = self._resolve_coordinator()
        except CoordinatorError as exc:
            outcome.coordinator_error = {"code": exc.code, "message": str(exc)}
            LOG.warning("Report coordinator could not be resolved run=%s code=%s",
                       draft.report_run_id, exc.code)
            return None
        except Exception:  # noqa: BLE001 - the coordinator is optional: nothing about it may fail the run
            LOG.exception("Report coordinator resolution failed unexpectedly run=%s", draft.report_run_id)
            outcome.coordinator_error = {"code": CODE_UNEXPECTED, "message": "El coordinator no pudo prepararse."}
            return None

        try:
            coordinator_input = build_coordinator_input(draft)
        except Exception:  # noqa: BLE001 - same: a draft the contract rejects skips coordination, keeps the draft
            LOG.exception("Report coordinator input could not be built run=%s", draft.report_run_id)
            outcome.coordinator_error = {"code": CODE_INVALID_INPUT,
                                         "message": "El borrador no entra en la entrada del coordinator."}
            return None

        async def on_attempt(attempt: CoordinatorAttempt) -> None:
            outcome.attempts.append(attempt.summary())
            if self.record_coordinator_usage is None:
                return
            try:
                recorded = self.record_coordinator_usage(draft.report_run_id, attempt.usage_event)
                if inspect.isawaitable(recorded):
                    await recorded
            except Exception:
                LOG.exception("Report coordinator usage could not be recorded run=%s", draft.report_run_id)

        try:
            decision = await coordinator.coordinate(coordinator_input, on_attempt=on_attempt)
        except CoordinatorError as exc:
            outcome.ran = True
            outcome.coordinator_error = {"code": exc.code, "message": str(exc)}
            LOG.warning("Report coordinator failed safely run=%s code=%s", draft.report_run_id, exc.code)
            return None
        except Exception:  # noqa: BLE001 - an unexpected coordinator bug never invalidates the draft
            LOG.exception("Report coordinator failed unexpectedly run=%s", draft.report_run_id)
            outcome.ran = True
            outcome.coordinator_error = {"code": CODE_UNEXPECTED, "message": "El coordinator falló de forma inesperada."}
            return None

        outcome.ran = True
        outcome.decision = decision
        return decision

    async def _record_extra_usage(self, outcome: CoordinationOutcome, section: ReportSection) -> None:
        if not (self.record_extra_usage and section.ai_usage_events):
            return
        try:
            recorded = self.record_extra_usage(section)
            if inspect.isawaitable(recorded):
                await recorded
        except Exception:
            outcome.extra_usage_record_failures += 1
            LOG.exception("Extra analysis usage could not be recorded run=%s key=%s",
                          section.report_run_id, section.key)
