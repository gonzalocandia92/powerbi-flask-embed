"""Stable, consumer-agnostic contracts for analytical execution."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from app.services.llm import CachePolicy


class AnalyticsError(Exception):
    """Base exception for the internal analytics API."""


class AnalyticsReportNotFoundError(AnalyticsError):
    """Raised when an internal ``Report.id`` cannot be resolved."""


class AnalyticsBillingLimitExceededError(AnalyticsError):
    """Raised when billing preflight rejects an execution."""


class AnalyticsModelError(AnalyticsError):
    """Raised when the requested execution model cannot be resolved."""


class AnalyticsConfigurationError(AnalyticsError):
    """Raised when the execution request or runtime configuration is invalid."""


class AnalyticsUnavailableError(AnalyticsConfigurationError):
    """The preparation could not reach a dependency (the context database): transient, worth retrying.

    A subclass so consumers that only know ``AnalyticsConfigurationError`` keep treating it as before; a consumer
    that can wait (Reporting) retries it and, if it persists, fails that one question instead of the whole run.
    """


@dataclass
class AnalyticsRequest:
    report_id: int
    question: str
    history: list[dict[str, Any]] = field(default_factory=list)
    source: str = "internal"
    execution_id: str | None = None
    model_key: str | None = None
    service_tier: str | None = None
    cache_policy: CachePolicy | None = None
    trace_context: dict[str, Any] = field(default_factory=dict)
    # Skills fixed by an internal consumer (e.g. Reporting). When non-empty the
    # dynamic skill selector is skipped and these skills, plus their declared
    # companions, define the route. Empty keeps the regular routing.
    required_skill_keys: list[str] = field(default_factory=list)
    # Advanced override for consumers that have explicitly resolved all roles.
    role_configuration: Any | None = None


@dataclass(frozen=True)
class AnalyticsFailure:
    """Provider-neutral, sanitized description of why an execution failed (never a raw provider message).

    ``retryable`` is the Analytics layer's own verdict that the SAME execution may succeed if repeated
    (temporary provider condition); consumers decide whether and how often to act on it.
    """

    reason: str | None = None
    scope: str | None = None  # e.g. "main_model"
    retryable: bool = False
    provider: str | None = None
    http_status: int | None = None
    provider_error_code: str | None = None


@dataclass
class AnalyticsResult:
    answer: str
    report_id: int
    tool_rounds: int = 0
    tools_called: list[dict[str, Any]] = field(default_factory=list)
    dax_query: str | None = None
    # Raw rows of the successful DAX executions behind ``answer`` (bounded): ``[{"rows", "total_rows",
    # "truncated"}]``. Plain data, no interpretation; consumers (e.g. report evidence) decide what to do with it.
    dax_results: list[dict[str, Any]] = field(default_factory=list)
    model_key: str | None = None
    model: str | None = None
    provider: str | None = None
    gateway: str | None = None
    service_tier: str | None = None
    actual_model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    ai_usage_events: list[dict[str, Any]] = field(default_factory=list)
    had_error: bool = False
    error_message: str | None = None
    failure_reason: str | None = None
    recovered_errors: list[dict[str, Any]] = field(default_factory=list)
    # Structured companion of ``failure_reason`` (set whenever ``had_error``); ``None`` on success.
    failure: AnalyticsFailure | None = None
    route_metadata_json: dict[str, Any] | None = None
    route_validation_warnings: list[str] = field(default_factory=list)
    # Curated notes from the skills of the active route; empty when none apply.
    semantic_notes: list[str] = field(default_factory=list)
    latency_by_component_ms: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None
    execution_metadata: dict[str, Any] = field(default_factory=dict)
    # Existing evaluation persistence consumes these two agent diagnostics.
    model_metadata: dict[str, Any] = field(default_factory=dict)
    complexity_assessment: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a compatibility payload for existing persistence adapters."""
        return asdict(self)


@dataclass(frozen=True)
class PreparedAnalyticsExecution:
    """Opaque, preflighted execution; consumers must not inspect its internals."""

    request: AnalyticsRequest = field(repr=False)
    context: Any = field(repr=False)
    owner: object = field(repr=False, compare=False)


class AnalyticsExecutor(Protocol):
    async def prepare(self, request: AnalyticsRequest) -> PreparedAnalyticsExecution:
        ...

    async def execute_prepared(
        self,
        prepared: PreparedAnalyticsExecution,
        *,
        history: list[dict[str, Any]] | None = None,
        execution_id: str | None = None,
        trace_context: dict[str, Any] | None = None,
    ) -> AnalyticsResult:
        ...

    async def execute(self, request: AnalyticsRequest) -> AnalyticsResult:
        ...
