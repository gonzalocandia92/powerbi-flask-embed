"""How a run is PRESENTED (AI renderer, stage 5): what it presents, both versions as HTML, and "Regenerar diseño".

A thin adapter over ``ArtifactService`` (reads) and ``DesignRegenerator`` (the only write). Staff who can open a
review may look; regenerating spends AI tokens (role ``report_designer``), so it also needs ``is_admin``, like
launching a report. Every refusal is JSON (``401`` logged out, ``403`` not allowed), never a redirect a ``fetch``
would follow, and every view carries an access mark (a test enforces it). Its own blueprint, so the review API keeps
its "staff, nothing else" contract and generating reports never depends on reviewing them.
"""
from __future__ import annotations

import asyncio
import logging
from functools import wraps

from flask import Blueprint, Response, current_app, jsonify, request, url_for
from flask_login import current_user

from app.services.reporting.artifact_service import ArtifactService
from app.services.reporting.design_regeneration import (
    DESIGN_SYSTEM_UNAVAILABLE, RUN_NOT_FOUND, RegenerationError, build_design_regenerator,
)
from app.services.reporting.design_systems import design_systems
from app.services.reporting.presentation_settings import ai_presentation_enabled
from app.services.reporting.versions import HTML_RENDERER_AI_V1
from app.utils.decorators import staff_required
from app.utils.request_args import valid_run_id

from .review_urls import template_url

LOG = logging.getLogger(__name__)

bp = Blueprint("ai_reporting_presentation", __name__, url_prefix="/admin/ai-reporting")

ACCESS_MARK = "__access__"
ACCESS_PRESENTATION_READ = "presentation_read"
ACCESS_PRESENTATION_ADMIN = "presentation_admin"
VERSIONS = ("standard", "presented")

# Stored report HTML is shown on its own page: no scripts, no network, a unique origin (``sandbox``).
HTML_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:",
}
_STATUS = {RUN_NOT_FOUND: 404, DESIGN_SYSTEM_UNAVAILABLE: 400}


def _error(message: str, code: str, status: int):
    response = jsonify({"error": message, "code": code})
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _guarded(view, mark: str, *, admin: bool):
    """Staff with backoffice access (JSON refusals); ``admin`` also requires ``is_admin``. Errors leave as JSON."""
    @wraps(view)
    def inner(*args, **kwargs):
        if admin and not getattr(current_user, "is_admin", False):
            return _error("Se requieren permisos de administrador.", "admin_required", 403)
        try:
            return view(*args, **kwargs)
        except RegenerationError as exc:
            return _error(str(exc), exc.code, _STATUS.get(exc.code, 409))
        except Exception:  # noqa: BLE001 - never leak internals; the log has the detail
            LOG.exception("[ReportPresentation] %s failed", view.__name__)
            return _error("No se pudo completar la operación.", "internal_error", 500)
    wrapper = staff_required(json=True)(inner)
    setattr(wrapper, ACCESS_MARK, mark)
    return wrapper


def presentation_reader(view):
    return _guarded(view, ACCESS_PRESENTATION_READ, admin=False)


def presentation_admin(view):
    return _guarded(view, ACCESS_PRESENTATION_ADMIN, admin=True)


def _artifacts() -> ArtifactService:
    return ArtifactService()


def _regenerator():
    return build_design_regenerator(dict(current_app.config))


def _run_id(run_id: str) -> str:
    checked = valid_run_id(run_id)
    if checked is None:
        raise RegenerationError(RUN_NOT_FOUND)
    return checked


def presentation_ui_endpoints() -> dict[str, str]:
    """URL templates (``{run_id}``) the review detail's presentation card reads."""
    name = bp.name + "."
    return {
        "presentation": template_url(name + "run_presentation", run=True),
        "regenerate": template_url(name + "regenerate_design", run=True),
    }


def _html_url(run_id: str, version: str) -> str:
    return url_for(bp.name + ".run_html", run_id=run_id, version=version)


def _html_payload(loaded, run_id: str, version: str) -> dict | None:
    if loaded is None or loaded.artifact is None:
        return None
    record = loaded.artifact
    is_ai = record.renderer_version == HTML_RENDERER_AI_V1
    return {"kind": "ai" if is_ai else "standard", "renderer": record.renderer_version, "revision": record.revision,
            "artifact_id": record.id, "design_system": (record.metadata or {}).get("design_system") if is_ai else None,
            "html_url": _html_url(run_id, version)}


def presentation_payload(run_id: str, *, artifacts: ArtifactService, regenerator) -> dict:
    """What the run presents, its standard version and whether "Regenerar diseño" is available. No content."""
    if regenerator.leases.get_run(run_id) is None:
        raise RegenerationError(RUN_NOT_FOUND)
    is_admin = bool(getattr(current_user, "is_admin", False))
    availability = regenerator.availability(run_id)
    reason = availability.reason if not availability.allowed else (None if is_admin else "admin_required")
    return {
        "run_id": run_id,
        "presented": _html_payload(artifacts.get_presented_html(run_id, persisted_only=True), run_id, "presented"),
        "standard": _html_payload(artifacts.get_html(run_id, persisted_only=True), run_id, "standard"),
        "requested": regenerator.frozen_settings(run_id).to_payload(),
        "ai_enabled": ai_presentation_enabled(current_app.config),
        "design_systems": design_systems.options(),
        "regenerate": {"allowed": reason is None, "reason": reason},
    }


@bp.route("/report-runs/<run_id>/presentation", methods=["GET"])
@presentation_reader
def run_presentation(run_id: str):
    run_id = _run_id(run_id)
    response = jsonify(presentation_payload(run_id, artifacts=_artifacts(), regenerator=_regenerator()))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/report-runs/<run_id>/presentation/<version>.html", methods=["GET"])
@presentation_reader
def run_html(run_id: str, version: str):
    """The stored HTML exactly as saved: ``standard`` (the deterministic HTML, revision 1) or ``presented`` (what the PDF uses)."""
    run_id = _run_id(run_id)
    if version not in VERSIONS:
        return _error("Versión desconocida.", "unknown_version", 404)
    artifacts = _artifacts()
    loaded = (artifacts.get_html if version == "standard" else artifacts.get_presented_html)(
        run_id, persisted_only=True)
    if loaded is None or loaded.artifact is None:
        return _error("La ejecución no tiene ese HTML guardado.", "html_not_found", 404)
    return Response(loaded.html, mimetype="text/html", headers=HTML_HEADERS)


@bp.route("/report-runs/<run_id>/regenerate-design", methods=["POST"])
@presentation_admin
def regenerate_design(run_id: str):
    """Design the run again. Body (optional): ``{"design_system_id": "..."}``. Synchronous: a designer call and
    a print check (bounded by ``REPORT_DESIGNER_TIMEOUT_MS``), within the proxy's read timeout."""
    run_id = _run_id(run_id)
    data = request.get_json(silent=True)
    if data is not None and not isinstance(data, dict):
        return _error("Se requiere un objeto JSON.", "invalid_request", 400)
    design_system_id = (data or {}).get("design_system_id")
    if design_system_id is not None and not isinstance(design_system_id, str):
        return _error("El design system debe ser un texto.", "invalid_request", 400)
    regenerator = _regenerator()
    outcome = asyncio.run(regenerator.regenerate(run_id, design_system_id=design_system_id))
    artifacts = _artifacts()
    response = jsonify({"outcome": outcome.to_payload(),
                        "presentation": presentation_payload(run_id, artifacts=artifacts, regenerator=regenerator)})
    response.headers["Cache-Control"] = "no-store"
    return response
