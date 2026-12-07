"""AI presentation of a finished run: design → PrintCheck → store → present. Optional by construction.

Runs AFTER the FinalReport and its standard HTML revision are stored. Every step that can fail returns a
``PresentationOutcome`` with a ``fallback_reason`` instead of raising: the run keeps presenting the standard HTML and still
ends ``completed`` (a presentation never degrades a report that is already valid). The run's pointer moves only
after the design validated, printed within range and both artifacts were stored, so a half-done design is never
what the run presents.

Collaborators are injected (designer resolver, artifacts, design systems, print check, usage recorder), so this
module has no DB, Flask or provider dependency of its own.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .artifact_service import ArtifactPersistenceError, ArtifactService
from .artifacts import ArtifactRecord
from .design_systems import DesignSystemError, DesignSystemRegistry, design_systems as default_design_systems
from .designer import DesignerAttempt, ReportDesigner, ReportDesignerError
from .final_report_v131 import FinalReportV131
from .presentation_settings import PRESENTATION_AI, PresentationSettings
from .print_check import PrintCheck
from .versions import HTML_RENDERER_AI_V1

LOG = logging.getLogger(__name__)

PRESENTED_AI = "ai"
PRESENTED_STANDARD = "standard"

FALLBACK_DISABLED = "ai_presentation_disabled"
FALLBACK_UNSUPPORTED_SCHEMA = "presentation_unsupported_schema"
FALLBACK_NO_SOURCE = "presentation_source_unavailable"
FALLBACK_DESIGN_SYSTEM = "design_system_unavailable"
FALLBACK_ARTIFACT = "presentation_artifact_failed"
FALLBACK_UNEXPECTED = "presentation_failed"
FALLBACK_SUPERSEDED = "presentation_superseded"  # the caller's guard refused moving the pointer (lost its lock)

UsageRecorder = Callable[[dict[str, Any]], None]
PointerGuard = Callable[[], bool]


@dataclass(frozen=True)
class PresentationOutcome:
    """What the run presents and why. ``to_payload`` goes to ``result_json["presentation"]`` (no content)."""
    mode: str
    presented: str = PRESENTED_STANDARD
    fallback_reason: str | None = None
    html_artifact_id: int | None = None
    layout_artifact_id: int | None = None
    design_system: dict[str, str] | None = None
    print_check: dict[str, Any] | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def presented_renderer(self) -> str | None:
        return HTML_RENDERER_AI_V1 if self.presented == PRESENTED_AI else None

    def to_payload(self) -> dict[str, Any]:
        return {"mode": self.mode, "presented": self.presented, "fallback_reason": self.fallback_reason,
                "html_artifact_id": self.html_artifact_id, "layout_artifact_id": self.layout_artifact_id,
                "design_system": self.design_system, "print_check": self.print_check,
                "attempts": list(self.attempts), "validation_errors": list(self.errors)[:20]}


def disabled_outcome() -> PresentationOutcome:
    """A run that asked for AI while the kill switch is off: recorded, nothing called."""
    return PresentationOutcome(PRESENTATION_AI, fallback_reason=FALLBACK_DISABLED)


class AiPresenter:
    def __init__(self, *, resolve_designer: Callable[[], ReportDesigner], artifacts: ArtifactService,
                 print_check: PrintCheck, registry: DesignSystemRegistry | None = None,
                 record_usage: UsageRecorder | None = None):
        self.resolve_designer = resolve_designer
        self.artifacts = artifacts
        self.print_check = print_check
        self.registry = registry or default_design_systems
        self.record_usage = record_usage
        self.usage_record_failures = 0

    async def present(self, run_id: str, report: Any, settings: PresentationSettings, *,
                      source: ArtifactRecord | None, guard: PointerGuard | None = None) -> PresentationOutcome:
        """``guard`` (optional) is asked right before the pointer moves; ``False`` keeps what the run presents.

        The run executor needs none (it owns the run's lease). "Regenerar diseño" passes one that confirms it
        still holds the review's preparation lock, so a design never replaces the HTML a PDF is being made from.
        """
        try:
            return await self._present(run_id, report, settings, source, guard)
        except Exception:  # noqa: BLE001 - the presentation is optional: an unforeseen error is a fallback too
            LOG.exception("[ReportPresentation] run=%s unexpected failure", run_id)
            return PresentationOutcome(PRESENTATION_AI, fallback_reason=FALLBACK_UNEXPECTED)

    async def _present(self, run_id: str, report: Any, settings: PresentationSettings,
                       source: ArtifactRecord | None, guard: PointerGuard | None) -> PresentationOutcome:
        fallback = self._fallback
        if not isinstance(report, FinalReportV131):
            return fallback(run_id, FALLBACK_UNSUPPORTED_SCHEMA)
        if source is None:  # without its FinalReport artifact a design would have no lineage for the PDF
            return fallback(run_id, FALLBACK_NO_SOURCE)
        try:
            system = self.registry.get(settings.design_system_id)
        except DesignSystemError:
            LOG.warning("[ReportPresentation] run=%s design system %r unavailable", run_id,
                        settings.design_system_id, exc_info=True)
            return fallback(run_id, FALLBACK_DESIGN_SYSTEM)
        provenance = system.provenance()
        attempts: list[dict[str, Any]] = []
        try:
            designer = self.resolve_designer()
            outcome = await designer.design(report, system, report_run_id=run_id,
                                            on_attempt=lambda attempt: self._on_attempt(attempt, attempts))
        except ReportDesignerError as exc:
            return fallback(run_id, exc.code, design_system=provenance, attempts=attempts,
                            errors=list(getattr(exc, "errors", []) or []))
        checked = await self.print_check.check(outcome.html)
        if not checked.ok:
            return fallback(run_id, checked.reason, design_system=provenance, attempts=attempts,
                            print_check=checked.to_payload())
        metadata = outcome.metadata()
        try:
            layout = self.artifacts.save_presentation_layout(
                run_id, outcome.layout_html, schema_version=report.schema_version,
                layout_contract=outcome.layout_contract, extra_metadata={"design_system": provenance})
            html = self.artifacts.save_designed_html(
                run_id, outcome.html, schema_version=report.schema_version, source=source, layout=layout,
                extra_metadata={**metadata, "print_check": checked.to_payload()})
            if guard is not None and not guard():  # the stored revisions stay as unused, append-only extras
                return fallback(run_id, FALLBACK_SUPERSEDED, design_system=provenance, attempts=attempts,
                                print_check=checked.to_payload())
            self.artifacts.set_presented_html(run_id, html.id)
        except ArtifactPersistenceError:
            LOG.exception("[ReportPresentation] run=%s could not store the design", run_id)
            return fallback(run_id, FALLBACK_ARTIFACT, design_system=provenance, attempts=attempts,
                            print_check=checked.to_payload())
        LOG.info("[ReportPresentation] run=%s presented=%s design_system=%s pages=%s attempts=%s",
                 run_id, HTML_RENDERER_AI_V1, system.ref, checked.pages, len(attempts))
        return PresentationOutcome(PRESENTATION_AI, PRESENTED_AI, None, html.id, layout.id, provenance,
                                   checked.to_payload(), attempts)

    def _on_attempt(self, attempt: DesignerAttempt, attempts: list[dict[str, Any]]) -> None:
        attempts.append(attempt.summary())
        if self.record_usage is None:
            return
        try:
            self.record_usage(attempt.usage_event)
        except Exception:  # noqa: BLE001 - a ledger failure is counted, never allowed to cost the design
            self.usage_record_failures += 1
            LOG.exception("[ReportPresentation] designer usage could not be recorded")

    @staticmethod
    def _fallback(run_id: str, reason: str | None, **details: Any) -> PresentationOutcome:
        LOG.warning("[ReportPresentation] run=%s fallback=%s (standard HTML stays presented)", run_id, reason)
        return PresentationOutcome(PRESENTATION_AI, PRESENTED_STANDARD, reason or FALLBACK_UNEXPECTED, **details)


def unexpected_outcome() -> PresentationOutcome:
    """The presentation stage broke outside the presenter (e.g. wiring): the standard HTML stays presented."""
    return PresentationOutcome(PRESENTATION_AI, fallback_reason=FALLBACK_UNEXPECTED)
