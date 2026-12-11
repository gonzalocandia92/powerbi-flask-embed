"""Consumer-agnostic analytical execution API."""

from .contracts import (
    AnalyticsBillingLimitExceededError,
    AnalyticsConfigurationError,
    AnalyticsError,
    AnalyticsExecutor,
    AnalyticsFailure,
    AnalyticsModelError,
    AnalyticsReportNotFoundError,
    AnalyticsRequest,
    AnalyticsResult,
    AnalyticsUnavailableError,
    PreparedAnalyticsExecution,
)
from .engine import KlaraAnalyticsEngine, build_analytics_engine
from .retry import (
    AnalyticsRetryPolicy,
    PreparationRetryPolicy,
    RetryingAnalyticsExecutor,
    TransientFailureRetryPolicy,
    build_preparation_retry_policy,
    build_retry_policy,
)
from .report_skills import ReportSkillCatalog, list_effective_skills_for_report

__all__ = [
    "AnalyticsBillingLimitExceededError",
    "AnalyticsConfigurationError",
    "AnalyticsError",
    "AnalyticsExecutor",
    "AnalyticsFailure",
    "AnalyticsRetryPolicy",
    "AnalyticsUnavailableError",
    "PreparationRetryPolicy",
    "RetryingAnalyticsExecutor",
    "TransientFailureRetryPolicy",
    "build_preparation_retry_policy",
    "build_retry_policy",
    "AnalyticsModelError",
    "AnalyticsReportNotFoundError",
    "AnalyticsRequest",
    "AnalyticsResult",
    "PreparedAnalyticsExecution",
    "KlaraAnalyticsEngine",
    "build_analytics_engine",
    "ReportSkillCatalog",
    "list_effective_skills_for_report",
]
