"""Regenerate the AI design of a finished run ("Regenerar diseño"): one more presented revision, the standard HTML untouched.

Allowed only while what the run presents is still free to change: the run finished with a reviewable status and its
review (round 1) does not exist yet or is a ``draft`` with no PDF pinned. Once a PDF is pinned the reviewer decides
on THAT document, so its design can no longer move.

The review's preparation lease is the lock. Regenerating takes the same lease "Generar PDF" takes (creating the draft
when there is none), renews it while the designer works (a design can outlast one lease) and confirms it still holds
it right before the pointer moves (``AiPresenter``'s guard). So a PDF is never made from a design that is being
replaced, and two regenerations never interleave.

Collaborators are injected (lease store, artifacts, presenter builder, frozen settings, clock): no Flask and no SQL
here. ``build_design_regenerator`` is the production wiring.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from app.persistence.review_states import STATUS_DRAFT
from app.persistence.run_states import REVIEWABLE_STATUSES

from .artifact_service import ArtifactService
from .design_systems import DEFAULT_DESIGN_SYSTEM_ID, DesignSystemRegistry, design_systems as default_design_systems
from .presentation_settings import PRESENTATION_AI, PresentationSettings
from .presenter import AiPresenter, PresentationOutcome
from .review_contracts import CLAIM_BUSY, CLAIM_SETTLED, PreparationClaim, ReviewView, RunView

LOG = logging.getLogger(__name__)

DEFAULT_ROUND = 1

# Why a run cannot be redesigned right now (``RegenerationError.code`` / ``Availability.reason``).
DISABLED = "ai_presentation_disabled"
RUN_NOT_FOUND = "run_not_found"
RUN_NOT_COMPLETED = "run_not_completed"
REVIEW_PINNED = "review_pinned"
PREPARATION_IN_PROGRESS = "preparation_in_progress"
SOURCE_UNAVAILABLE = "presentation_source_unavailable"
DESIGN_SYSTEM_UNAVAILABLE = "design_system_unavailable"

MESSAGES = {
    DISABLED: "La presentación con IA está deshabilitada en este entorno.",
    RUN_NOT_FOUND: "La ejecución no existe.",
    RUN_NOT_COMPLETED: "La ejecución todavía no terminó correctamente.",
    REVIEW_PINNED: "La revisión ya tiene su PDF fijado: el diseño no puede cambiar.",
    PREPARATION_IN_PROGRESS: "Se está generando el PDF o un diseño de este informe. Intentá en unos minutos.",
    SOURCE_UNAVAILABLE: "La ejecución no tiene guardados el informe final y su HTML estándar.",
    DESIGN_SYSTEM_UNAVAILABLE: "El design system elegido no está disponible.",
}


class RegenerationError(Exception):
    def __init__(self, code: str):
        super().__init__(MESSAGES.get(code, code))
        self.code = code


@dataclass(frozen=True)
class Availability:
    """Whether "Regenerar diseño" may be offered now; advisory (``regenerate`` re-checks under the lock)."""
    allowed: bool
    reason: str | None = None


class PreparationLeases(Protocol):
    """What this needs from the review store (``SqlReviewStore`` satisfies it)."""

    def get_run(self, run_id: str) -> RunView | None: ...

    def get_review_for_run(self, run_id: str, round: int = DEFAULT_ROUND) -> ReviewView | None: ...

    def claim_preparation(self, run_id: str, round: int, *, now: datetime,
                          lease_seconds: float) -> PreparationClaim: ...

    def renew_preparation(self, review_id: int, *, held_since: datetime, now: datetime) -> bool: ...

    def release_preparation(self, review_id: int) -> None: ...


PresenterBuilder = Callable[[RunView], AiPresenter]
FrozenSettings = Callable[[str], PresentationSettings]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class _Lease:
    """The preparation lease held for one regeneration: renewed on a timer, confirmed before the pointer moves."""

    def __init__(self, leases: PreparationLeases, review: ReviewView, clock: Callable[[], datetime]):
        self.leases, self.review_id, self.clock = leases, review.id, clock
        self.held_since = review.updated_at
        self.lost = False

    def renew(self) -> bool:
        if self.lost:
            return False
        now = self.clock()
        try:
            renewed = self.leases.renew_preparation(self.review_id, held_since=self.held_since, now=now)
        except Exception:  # noqa: BLE001 - a store failure means we can no longer prove we hold the lock
            LOG.exception("[DesignRegeneration] review=%s lease renewal failed", self.review_id)
            renewed = False
        if renewed:
            self.held_since = now
        else:
            self.lost = True
        return renewed


class DesignRegenerator:
    def __init__(self, *, leases: PreparationLeases, artifacts: ArtifactService, build_presenter: PresenterBuilder,
                 frozen_settings: FrozenSettings, enabled: bool, lease_seconds: float,
                 registry: DesignSystemRegistry | None = None, clock: Callable[[], datetime] | None = None,
                 round: int = DEFAULT_ROUND):
        self.leases = leases
        self.artifacts = artifacts
        self.build_presenter = build_presenter
        self.frozen_settings = frozen_settings
        self.enabled = enabled
        self.lease_seconds = float(lease_seconds)
        self.registry = registry or default_design_systems
        self.clock = clock or _utcnow
        self.round = round

    # ── reading ────────────────────────────────────────────────────────────────────────────────

    def availability(self, run_id: str) -> Availability:
        if not self.enabled:
            return Availability(False, DISABLED)
        run = self.leases.get_run(run_id)
        if run is None:
            return Availability(False, RUN_NOT_FOUND)
        if run.status not in REVIEWABLE_STATUSES:
            return Availability(False, RUN_NOT_COMPLETED)
        review = self.leases.get_review_for_run(run_id, self.round)
        if review is not None and (review.status != STATUS_DRAFT or review.has_pdf):
            return Availability(False, REVIEW_PINNED)
        return Availability(True)

    def settings_for(self, run_id: str, design_system_id: str | None = None) -> PresentationSettings:
        """The design system asked for, else the one the run froze, else the default one."""
        if design_system_id is None:
            frozen = self.frozen_settings(run_id)
            design_system_id = frozen.design_system_id if frozen.is_ai else DEFAULT_DESIGN_SYSTEM_ID
        if design_system_id not in self.registry.ids():
            raise RegenerationError(DESIGN_SYSTEM_UNAVAILABLE)
        return PresentationSettings(PRESENTATION_AI, design_system_id)

    # ── regenerating ───────────────────────────────────────────────────────────────────────────

    async def regenerate(self, run_id: str, *, design_system_id: str | None = None) -> PresentationOutcome:
        """Design the run again and present it. Raises ``RegenerationError`` when it is not allowed.

        A design that fails (designer, print check, storage) is NOT an error: the outcome carries its
        ``fallback_reason`` and the run keeps presenting what it presented before.
        """
        availability = self.availability(run_id)
        if not availability.allowed:
            raise RegenerationError(availability.reason)
        settings = self.settings_for(run_id, design_system_id)
        run = self.leases.get_run(run_id)
        claim = self.leases.claim_preparation(run_id, self.round, now=self.clock(), lease_seconds=self.lease_seconds)
        if claim.outcome == CLAIM_SETTLED:
            raise RegenerationError(REVIEW_PINNED)
        if claim.outcome == CLAIM_BUSY:
            raise RegenerationError(PREPARATION_IN_PROGRESS)
        try:
            if claim.review.has_pdf:  # pinned between the availability check and the claim
                raise RegenerationError(REVIEW_PINNED)
            return await self._regenerate_owned(run, settings, _Lease(self.leases, claim.review, self.clock))
        finally:
            self._release(claim.review.id)

    async def _regenerate_owned(self, run: RunView, settings: PresentationSettings,
                                lease: _Lease) -> PresentationOutcome:
        loaded = self.artifacts.get_final_report(run.id)
        original = self.artifacts.get_html(run.id, persisted_only=True)
        if loaded is None or loaded.artifact is None or original is None or original.artifact is None:
            raise RegenerationError(SOURCE_UNAVAILABLE)  # nothing to design from, or nothing to fall back to
        presenter = self.build_presenter(run)
        design = asyncio.ensure_future(presenter.present(run.id, loaded.report, settings, source=loaded.artifact,
                                                         guard=lease.renew))
        interval = max(self.lease_seconds / 3, 0.05)
        while True:
            done, _ = await asyncio.wait({design}, timeout=interval)
            if done:
                break
            lease.renew()  # a lost lease is only noticed here; the guard refuses moving the pointer
        outcome = design.result()
        LOG.info("[DesignRegeneration] run=%s design_system=%s presented=%s fallback=%s", run.id,
                 settings.design_system_id, outcome.presented, outcome.fallback_reason)
        return outcome

    def _release(self, review_id: int) -> None:
        try:
            self.leases.release_preparation(review_id)
        except Exception:  # noqa: BLE001 - the lease then just expires on its own
            LOG.exception("[DesignRegeneration] review=%s lease could not be released", review_id)


def build_design_regenerator(config: dict[str, Any], *, registry: DesignSystemRegistry | None = None) -> DesignRegenerator:
    """Production wiring: the SQL review store, stored artifacts, the run's frozen settings and the executor's
    presenter (``report_designer`` role, WeasyPrint print check, usage ledger under stage ``design``)."""
    from .presentation_settings import ai_presentation_enabled
    from .review_factory import preparation_lease_seconds
    from .review_store import SqlReviewStore
    from .run_executor import default_presenter
    from .run_store import ReportRunStore
    from .snapshot import presentation_from_snapshot

    artifacts = ArtifactService()

    def frozen(run_id: str) -> PresentationSettings:
        run = ReportRunStore().get(run_id)
        try:
            return presentation_from_snapshot(run.definition_snapshot_json if run is not None else {})
        except ValueError:
            return PresentationSettings()

    return DesignRegenerator(
        leases=SqlReviewStore(), artifacts=artifacts,
        build_presenter=lambda run: default_presenter(config, run.report_id, run.id, artifacts),
        frozen_settings=frozen, enabled=ai_presentation_enabled(config),
        # The review's own lease, so "Generar PDF" waits for a design exactly as for another PDF.
        lease_seconds=preparation_lease_seconds(), registry=registry)
