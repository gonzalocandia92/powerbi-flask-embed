"""Persistent model catalog, role resolution and client allowlists."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from app.models import AIModelConfig, AIModelGrant, AIModelRoleAssignment, ChatSession
from app.services import session_owner
from app.services.llm import ModelCapabilities, ModelConfig
from app.services.llm.profiles import PROFILES, profile_for


MODEL_API_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


class ModelSelectionError(ValueError):
    pass


@dataclass(frozen=True)
class ClientModelSelection:
    model: ModelConfig
    display_name: str
    requested_model_key: str | None
    source: str


@dataclass(frozen=True)
class ComponentSelection:
    role: str
    strategy: str
    model: ModelConfig | None
    source_scope: str
    source_scope_id: str | None
    # Winning DB assignment (None when the role fell back to code defaults).
    # Only used to *describe* the selection (admin UI); consumers use ``model``.
    assignment: AIModelRoleAssignment | None = None


def _scope_chain(*, report_id: int | None, empresa_id: int | None):
    scopes = []
    if report_id is not None:
        scopes.append(("report", str(report_id)))
    if empresa_id is not None:
        scopes.append(("empresa", str(empresa_id)))
    scopes.append(("global", None))
    return scopes


def _scope_query(query, model, scope_type: str, scope_id: str | None):
    query = query.filter(model.scope_type == scope_type)
    return query.filter(model.scope_id.is_(None)) if scope_id is None else query.filter(model.scope_id == scope_id)


def _api_key_for(record: AIModelConfig, config: dict[str, Any] | None = None) -> str | None:
    config = config or {}
    key_provider = "openrouter" if record.gateway == "openrouter" else record.provider
    env_name = MODEL_API_KEY_ENV.get(key_provider, f"{key_provider.upper()}_API_KEY")
    return config.get(env_name) or os.getenv(env_name)


def to_model_config(
    record: AIModelConfig,
    *,
    assignment: AIModelRoleAssignment | None = None,
    config: dict[str, Any] | None = None,
) -> ModelConfig:
    options = dict(record.provider_options_json or {})
    if assignment is not None:
        options.update(assignment.provider_options_json or {})
    return ModelConfig(
        model_key=record.model_key,
        physical_model=record.physical_model,
        provider=record.provider,
        gateway=record.gateway,
        max_output_tokens=(assignment.max_output_tokens if assignment and assignment.max_output_tokens else record.max_output_tokens),
        capabilities=ModelCapabilities(
            supports_tools=record.supports_tools,
            supports_reasoning=record.supports_reasoning,
            supports_cache_key=record.supports_cache_key,
            supports_flex=record.supports_flex,
            context_window=record.context_window,
        ),
        service_tier=(assignment.service_tier if assignment and assignment.service_tier is not None else record.default_service_tier),
        pricing_tier=record.pricing_tier,
        reasoning_effort=(None if assignment and assignment.thinking_mode == 'off' else
                          assignment.reasoning_effort if assignment and assignment.reasoning_effort is not None else record.default_reasoning_effort),
        provider_options=options,
        api_key=_api_key_for(record, config),
        family_key=record.family_key,
        family_options=dict(record.family_options_json or {}),
        thinking_mode=(assignment.thinking_mode if assignment and assignment.thinking_mode is not None else record.thinking_mode),
        default_verbosity=record.default_verbosity,
    )


def get_model_config(model_key: str, *, require_enabled: bool = True, config=None) -> ModelConfig:
    record = AIModelConfig.query.filter_by(model_key=model_key).first()
    if record is None or (require_enabled and not record.enabled):
        raise ModelSelectionError(f"Modelo no disponible: {model_key}")
    return to_model_config(record, config=config)


def model_readiness(record: AIModelConfig, *, config=None) -> dict[str, Any]:
    """Return safe operational readiness without exposing credentials."""
    blockers = []
    credential_configured = bool(_api_key_for(record, config))
    if not credential_configured:
        blockers.append("credential_missing")
    if record.family_key:
        profile = PROFILES.get(record.family_key)
        if profile is None:
            blockers.append("profile_unknown")
        else:
            try:
                profile.validate(to_model_config(record, config=config))
            except ValueError:
                blockers.append("profile_invalid")
    elif record.provider in {"anthropic", "openai", "deepseek"}:
        blockers.append("profile_unverified")
    pricing_configured = False
    try:
        from app.services import ai_billing
        ai_billing.validate_pricing_coverage(to_model_config(record, config=config))
        pricing_configured = True
    except Exception:
        blockers.append("pricing_missing")
    if not record.enabled:
        blockers.append("disabled")
    if record.validation_status != "passed":
        blockers.append("validation_pending")
    return {
        "credential_configured": credential_configured,
        "pricing_configured": pricing_configured,
        "ready_for_evaluation": bool(record.enabled and
                                      not (set(blockers) - {'profile_unverified', 'validation_pending'})),
        "ready_for_chat": bool(
            record.enabled and record.client_selectable and record.validation_status == "passed"
            and not blockers
        ),
        "blockers": blockers,
    }


def _effective_grants(*, report_id: int | None, empresa_id: int | None) -> list[AIModelGrant]:
    for scope_type, scope_id in _scope_chain(report_id=report_id, empresa_id=empresa_id):
        query = _scope_query(AIModelGrant.query, AIModelGrant, scope_type, scope_id)
        grants = query.order_by(AIModelGrant.id.asc()).all()
        if grants:
            return grants
    return []


def available_client_models(*, report_id: int | None, empresa_id: int | None, config=None) -> list[dict[str, Any]]:
    result = []
    for grant in _effective_grants(report_id=report_id, empresa_id=empresa_id):
        record = grant.model
        selectable = record.client_selectable if grant.client_selectable is None else grant.client_selectable
        if not grant.allowed or not record.enabled or not selectable or record.validation_status != "passed":
            continue
        model = to_model_config(record, config=config)
        result.append({
            "model_key": model.model_key,
            "display_name": record.display_name,
            "provider": model.provider,
            "gateway": model.gateway,
            "supports_reasoning": model.capabilities.supports_reasoning,
            "service_tier": model.service_tier,
            "is_default": bool(grant.is_default),
        })
    result.sort(key=lambda item: (not item["is_default"], item["display_name"].casefold()))
    return result


def resolve_client_selection(
    *,
    requested_model_key: str | None,
    session_model_key: str | None,
    report_id: int | None,
    empresa_id: int | None,
    config=None,
) -> ClientModelSelection | None:
    available = available_client_models(report_id=report_id, empresa_id=empresa_id, config=config)
    if not available:
        if requested_model_key:
            raise ModelSelectionError(f"Modelo no permitido para este reporte: {requested_model_key}")
        return None
    by_key = {item["model_key"]: item for item in available}
    if requested_model_key:
        selected_key, source = requested_model_key, "request"
        if selected_key not in by_key:
            raise ModelSelectionError(f"Modelo no permitido para este reporte: {selected_key}")
    elif session_model_key and session_model_key in by_key:
        selected_key, source = session_model_key, "session"
    else:
        selected = next((item for item in available if item["is_default"]), available[0])
        selected_key, source = selected["model_key"], "default"
    record = AIModelConfig.query.filter_by(model_key=selected_key).one()
    return ClientModelSelection(
        model=to_model_config(record, config=config),
        display_name=record.display_name,
        requested_model_key=requested_model_key,
        source=source,
    )


def session_model_key(
    conversation_id: str | None,
    *,
    report_id: int | None,
    owner_hash: str | None = None,
) -> str | None:
    """Model remembered by a session, only if the requester owns that session.

    The session must belong to ``report_id`` and to ``owner_hash``; legacy
    sessions without an owner are ignored (they are never reused either).
    """
    try:
        session_id = int(conversation_id) if conversation_id else None
    except (TypeError, ValueError):
        return None
    session = ChatSession.query.filter_by(id=session_id).first() if session_id is not None else None
    if session is None or report_id is None or session.report_id_fk != report_id:
        return None
    if not session_owner.owners_match(session.owner_hash, owner_hash):
        return None
    return session.last_model_key


# ---------------------------------------------------------------------------
# Role overrides: parsing, validation, capabilities and effective description.
# Everything the admin UI needs lives here so that no inheritance/capability
# logic is duplicated in JavaScript.
# ---------------------------------------------------------------------------

THINKING_MODES = ("on", "off")
# Roles whose consumer requires a model able to run with thinking off.
THINKING_OFF_CAPABLE_ROLES = frozenset({"query_rewriter"})


def role_overrides_from_payload(item: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize explicit role overrides. Empty/None means "inherit" (stored as NULL)."""
    item = item or {}
    thinking = item.get("thinking_mode") or None
    if thinking is not None and thinking not in THINKING_MODES:
        raise ValueError("thinking_mode must be on, off or empty (inherit)")
    raw_tokens = item.get("max_output_tokens")
    tokens = None
    if raw_tokens not in (None, ""):
        try:
            tokens = int(raw_tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_output_tokens must be a positive integer") from exc
        if tokens < 1:
            raise ValueError("max_output_tokens must be a positive integer")
    return {
        "thinking_mode": thinking,
        "reasoning_effort": item.get("reasoning_effort") or None,
        "max_output_tokens": tokens,
        "service_tier": item.get("service_tier") or None,
    }


def validate_role_assignment(role: str, record: AIModelConfig, assignment: AIModelRoleAssignment) -> None:
    """Validate the *resolved* config (model defaults + role overrides) against its family profile."""
    if assignment.thinking_mode == "off" and assignment.reasoning_effort:
        raise ValueError(f"{role}: reasoning_effort requires thinking_mode=on")
    if not record.family_key:
        return
    profile = PROFILES.get(record.family_key)
    if profile is None:
        raise ValueError(f"Unknown family_key for {role}")
    configured = to_model_config(record, assignment=assignment)
    profile.validate(configured)
    if role in THINKING_OFF_CAPABLE_ROLES:
        profile.validate_off_override(configured)


def model_role_defaults(record: AIModelConfig) -> dict[str, Any]:
    """Model-level defaults a role inherits when it does not override them."""
    return {
        "thinking_mode": record.thinking_mode,
        "reasoning_effort": record.default_reasoning_effort,
        "max_output_tokens": record.max_output_tokens,
        "service_tier": record.default_service_tier,
    }


def model_role_capabilities(record: AIModelConfig) -> dict[str, Any]:
    """Which role overrides make sense for this model, derived from its family profile."""
    profile = profile_for(record.family_key, record.provider, record.physical_model, record.gateway)
    thinking = profile.supports_thinking if profile else bool(record.supports_reasoning)
    levels = list(profile.reasoning_levels(record.physical_model)) if profile and thinking else []
    flex = bool(record.supports_flex and (profile is None or profile.supports_flex))
    return {
        "thinking_modes": list(THINKING_MODES) if thinking else [],
        "reasoning_levels": levels,
        "service_tiers": ["flex"] if flex else [],
        "max_output_tokens_limit": getattr(profile, "max_model_output_tokens", None) if profile else None,
    }


def model_role_meta(record: AIModelConfig) -> dict[str, Any]:
    return {"display_name": record.display_name, "defaults": model_role_defaults(record),
            "capabilities": model_role_capabilities(record)}


def _override_sources(assignment: AIModelRoleAssignment | None) -> dict[str, str]:
    """Mirror of the precedence rules in ``to_model_config`` (single place that knows them)."""
    a = assignment
    return {
        "thinking_mode": "role" if a and a.thinking_mode is not None else "model",
        "reasoning_effort": "role" if a and (a.thinking_mode == "off" or a.reasoning_effort is not None) else "model",
        "max_output_tokens": "role" if a and a.max_output_tokens else "model",
        "service_tier": "role" if a and a.service_tier is not None else "model",
    }


def describe_component(selection: ComponentSelection) -> dict[str, Any]:
    """Serializable view of a resolved component: effective, direct and origin of each value."""
    assignment = selection.assignment
    model = selection.model
    item: dict[str, Any] = {
        "strategy": selection.strategy,
        "model_key": model.model_key if model else None,
        "display_name": None,
        "source_scope": selection.source_scope,
        "source_scope_id": selection.source_scope_id,
        "effective": None,
        "effective_sources": None,
        "direct": None,
    }
    if model is not None:
        record = AIModelConfig.query.filter_by(model_key=model.model_key).first()
        item["display_name"] = record.display_name if record else model.model_key
        item["effective"] = {
            "thinking_mode": model.thinking_mode, "reasoning_effort": model.reasoning_effort,
            "max_output_tokens": model.max_output_tokens, "service_tier": model.service_tier,
        }
        item["effective_sources"] = _override_sources(assignment)
    return item


class CatalogModelRoleResolver:
    """Database assignments layered over the typed V1 resolver."""

    def __init__(self, fallback, *, report_id=None, empresa_id=None, selected_main=None,
                 config=None, fallback_strategies=None):
        self.fallback = fallback
        self.report_id = report_id
        self.empresa_id = empresa_id
        self.selected_main = selected_main
        self.config = config or {}
        self.fallback_strategies = dict(fallback_strategies or {})

    def _assignment(self, role: str, report_id=None, empresa_id=None):
        for scope_type, scope_id in _scope_chain(
            report_id=self.report_id if report_id is None else report_id,
            empresa_id=self.empresa_id if empresa_id is None else empresa_id,
        ):
            query = AIModelRoleAssignment.query.filter_by(role=role, is_active=True)
            query = _scope_query(query, AIModelRoleAssignment, scope_type, scope_id)
            assignment = query.order_by(AIModelRoleAssignment.id.desc()).first()
            if assignment is not None and (
                assignment.strategy != "model" or (assignment.model is not None and assignment.model.enabled)
            ):
                return assignment
        return None

    def component(self, role: str, *, report_id=None, empresa_id=None) -> ComponentSelection:
        assignment = self._assignment(role, report_id, empresa_id)
        if assignment is not None:
            model = (
                to_model_config(assignment.model, assignment=assignment, config=self.config)
                if assignment.strategy == "model" and assignment.model is not None else None
            )
            return ComponentSelection(
                role=role, strategy=assignment.strategy, model=model,
                source_scope=assignment.scope_type, source_scope_id=assignment.scope_id,
                assignment=assignment,
            )
        fallback_strategy = self.fallback_strategies.get(role, "model")
        if fallback_strategy != "model":
            return ComponentSelection(role, fallback_strategy, None, "fallback", None)
        model = self.fallback.resolve(role, report_id=report_id, empresa_id=empresa_id)
        return ComponentSelection(role, "model", model, "fallback", None)

    def resolve(self, role: str, *, report_id=None, empresa_id=None) -> ModelConfig:
        if role == "main_agent" and self.selected_main is not None:
            return self.selected_main
        component = self.component(role, report_id=report_id, empresa_id=empresa_id)
        if component.strategy != "model" or component.model is None:
            raise ModelSelectionError(f"El componente {role} usa estrategia {component.strategy}")
        return component.model


def build_catalog_resolver(settings, *, report_id=None, empresa_id=None, selection=None, config=None):
    from app.services.klara_execution import configured_model_roles
    fallback = configured_model_roles(settings, settings.role_configuration)
    return CatalogModelRoleResolver(
        fallback, report_id=report_id, empresa_id=empresa_id,
        selected_main=selection.model if selection else None, config=config,
        fallback_strategies={
            "query_rewriter": "model",
            "skill_selector": (
                "model" if settings.skill_router_settings.selector_enabled else "embeddings"
            ),
            "complexity_classifier": "disabled",
            # Reporting writer has no implicit model: it must be assigned explicitly.
            "report_writer": "disabled",
            # V1.1: report coordinator is optional; an unassigned role must never
            # block a report (CoordinationRunner treats this as a safe, contained
            # CoordinatorConfigurationError and falls back to "fixed" behaviour).
            "report_coordinator": "disabled",
            # V1.3: optional too. Unassigned => compiling a structure_prompt degrades to the
            # default structure (never blocks saving a definition or running a report).
            "structure_planner": "disabled",
            # AI presentation: optional. Unassigned => the run presents the standard HTML (the designer never blocks a report).
            "report_designer": "disabled",
        },
    )


def build_execution_resolver(settings, *, report_id=None, empresa_id=None, model_key=None, config=None):
    """Build effective execution roles with an optional trusted main-model override.

    Unlike ``resolve_client_selection``, this helper intentionally does not apply
    the Chat client allowlist. Consumers are responsible for authorizing any
    externally supplied model key before creating an analytics request.
    """
    selection = None
    if model_key is not None:
        selected = get_model_config(model_key, require_enabled=True, config=config)
        selection = ClientModelSelection(selected, model_key, model_key, "execution_override")
    return build_catalog_resolver(
        settings,
        report_id=report_id,
        empresa_id=empresa_id,
        selection=selection,
        config=config,
    )


class MainServiceTierResolver:
    """Per-execution main-agent tier without changing auxiliary role assignments."""

    def __init__(self, roles, main):
        self._roles = roles
        self._main = main

    def resolve(self, role, *, report_id=None, empresa_id=None):
        if role == "main_agent":
            return self._main
        return self._roles.resolve(role, report_id=report_id, empresa_id=empresa_id)

    def __getattr__(self, name):
        return getattr(self._roles, name)


def with_main_service_tier(roles, tier: str, *, report_id=None, empresa_id=None):
    """Validate a trusted tier override against the effective main model/profile."""
    from dataclasses import replace

    main = roles.resolve("main_agent", report_id=report_id, empresa_id=empresa_id)
    profile = PROFILES.get(main.family_key)
    if profile is None:
        raise ModelSelectionError("Service tier override requires a known model profile")
    if not main.api_key:
        raise ModelSelectionError("The selected model has no configured credential")
    normalized_tier = None if tier in {"standard", "default"} else tier
    if normalized_tier == "flex" and not main.capabilities.supports_flex:
        raise ModelSelectionError("The selected model does not support flex")
    effective = replace(main, service_tier=normalized_tier)
    try:
        profile.validate(effective)
    except ValueError as exc:
        raise ModelSelectionError(str(exc)) from exc
    return MainServiceTierResolver(roles, effective)


def evaluation_model_resolver(settings, model_key: str, *, report_id=None, empresa_id=None, config=None):
    return build_execution_resolver(
        settings, report_id=report_id, empresa_id=empresa_id,
        model_key=model_key, config=config,
    )
