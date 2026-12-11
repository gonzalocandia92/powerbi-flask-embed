"""
Core agent orchestration for Power BI chat.

This module contains the prompt manager, tool registry and async agent
orchestrator used by the chatbot flow. The legacy compatibility facade now
delegates to these classes and functions.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, cast
from zoneinfo import ZoneInfo

from app.services.observability import hash_identifier, observation_preview, start_observation
from app.services.turn_progress import (
    STAGE_QUERYING_DATA, STAGE_READING_SCHEMA, STAGE_SELECTING_SKILLS, STAGE_WRITING_ANSWER, report_stage,
)
from app.services.schema_retrieval_service import (
    RelevantSchemaProviderError,
    SchemaEmbeddingsUnavailable,
    retrieve_relevant_schema,
)
from app.services.skill_router import (
    PinnedSkillUnavailableError,
    RouteDecision,
    SkillRouterSettings,
    build_skill_router_settings,
    normalize_pinned_skill_keys,
    resolve_pinned_skill_route,
    resolve_skill_route,
    validate_dax_against_route,
)

from .powerbi_tools import execute_dax_query_local
from .llm import (CachePolicy, LLMMessage, LLMRequest, LLMRuntime, LiteLLMRuntime,
                  ModelConfig, ToolDefinition, ToolResult, LLMError,
                  is_transient_llm_error, provider_error_type, safe_error_metadata,
                  dynamic_section, stable_section)
from .llm.compat import normalize_history

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

DEFAULT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_HISTORY_LIMIT = 14
# Budget of DAX executions per turn (each requested execute_dax_query counts once).
DEFAULT_MAX_TOOL_ROUNDS = 15
# Scheduled reports answer broader questions than chat, so they get their own budget.
DEFAULT_REPORT_MAX_TOOL_ROUNDS = 20
# Successful schema retrievals the model may request per turn; extra requests get a notice, not an abort.
DEFAULT_MAX_SCHEMA_ROUNDS = 3
DEFAULT_REPORT_MAX_SCHEMA_ROUNDS = 3
# Anti-loop safety cap for failed schema retrievals per turn (failures never consume the DAX budget).
DEFAULT_MAX_SCHEMA_FAILURES = 6
# Failed DAX executions IN A ROW that end the turn; a successful execution resets the count.
DEFAULT_MAX_CONSECUTIVE_DAX_ERRORS = 7
DEFAULT_DEBUG_ENABLED = True
DEFAULT_PROMPT_CACHING_ENABLED = True
DEFAULT_SCHEMA_CONTEXT_TIMEOUT_SECONDS = 20
DEFAULT_TABLE_CONTEXT_LIMIT = 6
DEFAULT_MEASURE_CONTEXT_LIMIT = 10
VOYAGE_QUERY_EMBEDDING_MODEL = "voyage-4"
TOOL_ERROR_RESULT_MAX_CHARS = 3_000
TOOL_ERROR_RESULT_HEAD_CHARS = 1_800
TOOL_ERROR_RESULT_TAIL_CHARS = 800
SAFE_TECHNICAL_ERROR_ANSWER = (
    "Disculpa, me encontre con un inconveniente tecnico al procesar los datos. "
    "Por favor, intenta nuevamente mas tarde."
)
DAX_SQL_SYNTAX_BLOCKED_MESSAGE = (
    "Consulta bloqueada: no se permite sintaxis SQL en consultas DAX. "
    "Reescribi la consulta usando sintaxis DAX valida con EVALUATE."
)
# Transient schema retrieval failures are shown to the model with this prefix. It must never match
# ``_tool_output_is_error``: those outputs mark a permanent functional failure for the whole turn.
SCHEMA_CONTEXT_UNAVAILABLE_PREFIX = "Aviso:"
SCHEMA_CONTEXT_UNAVAILABLE_MESSAGE = (
    "Aviso: el contexto del modelo semantico no esta disponible en este momento "
    "(falla transitoria del servicio de busqueda semantica)."
)
SCHEMA_CONTEXT_DEGRADED_NOTE = (
    "Busqueda semantica no disponible: contexto aproximado por anclas de skills y coincidencia de nombres. "
    "Puede faltar algun objeto; si falta, podes reintentar get_schema_context con otra consulta."
)
SCHEMA_ROUND_LIMIT_MESSAGE = (
    "Aviso: limite de recuperacion de schema alcanzado en este turno. "
    "Usa el contexto ya recuperado y las medidas de las skills; no vuelvas a llamar get_schema_context."
)
SCHEMA_FAILURE_LIMIT_MESSAGE = (
    "Aviso: se agotaron los intentos de recuperacion de schema en este turno. "
    "Segui con las medidas de las skills y el contexto ya recuperado; no vuelvas a llamar get_schema_context."
)
TOOL_CALL_SKIPPED_BUDGET_MESSAGE = "No ejecutada: limite de consultas alcanzado en este turno."
BUDGET_EXHAUSTED_FINAL_INSTRUCTION = (
    "Se alcanzo el limite de consultas de este turno. No pidas mas herramientas. "
    "Responde ahora usando solamente los datos de las consultas DAX exitosas de este turno. "
    "Indica explicitamente que partes de lo pedido no pudieron calcularse y por que. "
    "No inventes ni estimes valores que no surjan de esas consultas."
)
TOOL_CALL_SKIPPED_DAX_ERRORS_MESSAGE = "No ejecutada: demasiadas consultas DAX fallidas seguidas en este turno."
DAX_ERROR_LIMIT_FINAL_INSTRUCTION = (
    "Fallaron varias consultas DAX seguidas en este turno. No pidas mas herramientas. "
    "Responde ahora usando solamente los datos de las consultas DAX exitosas de este turno. "
    "Indica explicitamente que partes de lo pedido no pudieron calcularse. "
    "No inventes ni estimes valores que no surjan de esas consultas."
)
# Recovered-error reasons of a turn that ended with a partial answer built from the DAX data it already had.
PARTIAL_ANSWER_TOOL_ROUND_LIMIT = "tool_round_limit"
PARTIAL_ANSWER_DAX_ERROR_LIMIT = "dax_error_limit"

TEMPORAL_CONTEXT_TIMEZONE = ZoneInfo("America/Argentina/Buenos_Aires")
TEMPORAL_CONTEXT_LOCATION = "Resistencia, Chaco, Argentina"

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEBUG_FILE_LOCK = threading.RLock()
_DEBUG_FILE_DEFAULT = _PROJECT_ROOT / "agent_core_debug.txt"


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _debug_print(label: str, payload: Any, *, enabled: bool = True) -> None:
    """Render debug traces for agent orchestration."""
    if not enabled:
        return
    try:
        if isinstance(payload, (dict, list)):
            rendered = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        else:
            rendered = str(payload)
    except Exception:
        rendered = repr(payload)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    message = f"\n{timestamp} [agent_core] {label}\n{rendered}\n"
    print(message, flush=True)
    _append_debug_to_file(message)


def _append_debug_to_file(message: str) -> None:
    """Append debug output to a txt file for later inspection."""
    debug_file_raw = os.getenv("CHAT_DEBUG_FILE")
    debug_file = Path(debug_file_raw).expanduser() if debug_file_raw else _DEBUG_FILE_DEFAULT

    try:
        debug_file.parent.mkdir(parents=True, exist_ok=True)
        with _DEBUG_FILE_LOCK:
            with debug_file.open("a", encoding="utf-8") as fh:
                fh.write(message)
                if not message.endswith("\n"):
                    fh.write("\n")
    except Exception as exc:
        logging.exception("Failed to write agent debug output to file: %s", debug_file)
        print(f"[agent_core] debug-file-error: {exc}", flush=True)


def _new_usage_totals() -> Dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0}


def _add_usage_totals(usage_totals: Optional[Dict[str, int]], *, input_tokens: int = 0, output_tokens: int = 0) -> None:
    if usage_totals is None:
        return

    usage_totals["input_tokens"] = int(usage_totals.get("input_tokens", 0)) + int(input_tokens or 0)
    usage_totals["output_tokens"] = int(usage_totals.get("output_tokens", 0)) + int(output_tokens or 0)


def _append_ai_usage_event(events: Optional[List[Dict[str, Any]]], **payload: Any) -> None:
    if events is None:
        return
    events.append(payload)


def _is_prompt_too_long_error(exc: Exception) -> bool:
    if isinstance(exc, LLMError):
        return exc.kind == "context_too_large"
    text = str(exc or "").strip().lower()
    return "prompt is too long" in text or "maximum" in text and "tokens" in text


def _estimate_text_tokens(text: str, *, chars_per_token: int) -> int:
    return max(1, len(text or "") // max(1, int(chars_per_token)))


def _coerce_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _tool_output_is_error(output: Any) -> bool:
    text = str(output or "").strip().lower()
    if not text:
        return False
    return (
        text.startswith("error:")
        or text.startswith("error tecnico")
        or text.startswith("error interno")
        or text.startswith("error obteniendo")
    )


def _schema_output_is_unavailable(output: Any) -> bool:
    return str(output or "").strip().startswith(SCHEMA_CONTEXT_UNAVAILABLE_PREFIX)


def _schema_unavailable_guidance(notice: str, consecutive_failures: int) -> str:
    if consecutive_failures >= 2:
        hint = (
            f"Fallaron {consecutive_failures} intentos seguidos: reintenta una vez con otra consulta "
            "o segui con las medidas de las skills y el contexto ya recuperado."
        )
    else:
        hint = (
            "Podes reintentar get_schema_context con otra consulta o seguir con las medidas "
            "de las skills y el contexto ya recuperado."
        )
    return f"{str(notice).strip()} {hint}"


_SQL_IN_DAX_PATTERNS = [
    ("SELECT ... FROM", re.compile(r"\bselect\b[\s\S]+?\bfrom\b", re.IGNORECASE)),
    ("GROUP BY", re.compile(r"\bgroup\s+by\b", re.IGNORECASE)),
    ("JOIN", re.compile(r"\b(?:inner|left|right|full|cross)\s+join\b|\bjoin\b", re.IGNORECASE)),
    ("WHERE", re.compile(r"\bwhere\b", re.IGNORECASE)),
    ("HAVING", re.compile(r"\bhaving\b", re.IGNORECASE)),
    ("UNION SELECT", re.compile(r"\bunion\s+select\b", re.IGNORECASE)),
    ("MUTATING SQL", re.compile(r"\b(?:insert|update|delete|drop|create|alter)\b", re.IGNORECASE)),
    ("SORT BY", re.compile(r"\bsort\s+by\b", re.IGNORECASE)),
]


def _strip_dax_literals_for_sql_detection(dax_query: str) -> str:
    text = str(dax_query or "")
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"--[^\r\n]*", " ", text)
    text = re.sub(r"'(?:''|[^'])*'", " ", text)
    text = re.sub(r'"(?:""|[^"])*"', " ", text)
    text = re.sub(r"\[[^\]]*\]", "[]", text)
    return text


def detect_sql_syntax_in_dax(dax_query: str) -> Optional[str]:
    """Return the matched SQL pattern label when a DAX query clearly contains SQL."""
    normalized = _strip_dax_literals_for_sql_detection(dax_query)
    for label, pattern in _SQL_IN_DAX_PATTERNS:
        if pattern.search(normalized):
            return label
    return None


# Successful DAX results kept per turn for report evidence (the newest win past the cap). The evidence extractor
# has its own per-section limits, so keeping more results never grows the writer's input: it only stops an early
# query (e.g. the ARS breakdown before its USD twin) from being dropped just because more queries came after it.
MAX_CAPTURED_DAX_RESULTS = 10
MAX_CAPTURED_DAX_ROWS = 50


def _captured_dax_result(output: Any) -> Optional[Dict[str, Any]]:
    """Raw rows of a SUCCESSFUL ``execute_dax_query`` output, bounded, for structured report evidence.

    Pure data capture: no interpretation, no formatting. Returns ``None`` for anything that is not a JSON row
    list (an error string, a scalar), so a failed query never contributes evidence.
    """
    try:
        parsed = json.loads(str(output or ""))
    except (TypeError, ValueError):
        return None
    total: Optional[int] = None
    truncated = False
    if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):
        total = parsed.get("total_rows") if isinstance(parsed.get("total_rows"), int) else None
        truncated = bool(parsed.get("truncated"))
        parsed = parsed["rows"]
    if not isinstance(parsed, list) or not parsed or not all(isinstance(row, dict) for row in parsed):
        return None
    rows = parsed[:MAX_CAPTURED_DAX_ROWS]
    total = max(total or 0, len(parsed))
    return {"rows": rows, "total_rows": total, "truncated": truncated or total > len(rows)}


def _compact_tool_result_for_model(output: Any) -> str:
    text = str(output or "")
    if not _tool_output_is_error(text) or len(text) <= TOOL_ERROR_RESULT_MAX_CHARS:
        return text

    omitted_chars = len(text) - TOOL_ERROR_RESULT_HEAD_CHARS - TOOL_ERROR_RESULT_TAIL_CHARS
    if omitted_chars <= 0:
        return text[:TOOL_ERROR_RESULT_MAX_CHARS]

    return (
        f"{text[:TOOL_ERROR_RESULT_HEAD_CHARS]}\n\n"
        f"[Tool result compactado: se omitieron {omitted_chars} caracteres del error para controlar el contexto.]\n\n"
        f"{text[-TOOL_ERROR_RESULT_TAIL_CHARS:]}"
    )


@dataclass
class RuntimeSettings:
    """Configuration for the Anthropic + tool runtime."""

    anthropic_api_key: Optional[str] = ANTHROPIC_API_KEY
    anthropic_model: str = DEFAULT_MODEL
    anthropic_max_tokens: int = DEFAULT_MAX_TOKENS
    history_limit: int = DEFAULT_HISTORY_LIMIT
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    max_schema_rounds: int = DEFAULT_MAX_SCHEMA_ROUNDS
    max_schema_failures: int = DEFAULT_MAX_SCHEMA_FAILURES
    max_consecutive_dax_errors: int = DEFAULT_MAX_CONSECUTIVE_DAX_ERRORS
    # Applied to ``source="report"`` executions by the default per-source execution policy.
    report_max_tool_rounds: int = DEFAULT_REPORT_MAX_TOOL_ROUNDS
    report_max_schema_rounds: int = DEFAULT_REPORT_MAX_SCHEMA_ROUNDS
    # When true, a turn with no semantic context (retrieval unavailable) and no DAX data ends as a
    # retryable ``semantic_model_unavailable`` failure instead of an answer without data (reports).
    require_semantic_context: bool = False
    debug_enabled: bool = DEFAULT_DEBUG_ENABLED
    prompt_caching_enabled: bool = DEFAULT_PROMPT_CACHING_ENABLED
    schema_context_timeout_seconds: int = DEFAULT_SCHEMA_CONTEXT_TIMEOUT_SECONDS
    skill_router_settings: SkillRouterSettings = field(default_factory=SkillRouterSettings)
    role_configuration: Any = field(default=None, repr=False)


def build_runtime_settings(config: Optional[Dict[str, Any]] = None) -> RuntimeSettings:
    """Build runtime settings from Flask config and environment variables."""
    config = config or {}

    def _cfg(name: str, default: Optional[str] = None) -> Optional[str]:
        value = config.get(name)
        if value is None:
            value = os.getenv(name, default)
        return value

    anthropic_api_key = _cfg("ANTHROPIC_API_KEY")

    model = _cfg("ANTHROPIC_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
    max_tokens_raw = _cfg("ANTHROPIC_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)) or str(DEFAULT_MAX_TOKENS)
    history_limit_raw = _cfg("CHAT_HISTORY_LIMIT", str(DEFAULT_HISTORY_LIMIT)) or str(DEFAULT_HISTORY_LIMIT)
    max_tool_rounds_raw = _cfg("CHAT_MAX_TOOL_ROUNDS", str(DEFAULT_MAX_TOOL_ROUNDS)) or str(DEFAULT_MAX_TOOL_ROUNDS)
    max_schema_rounds_raw = _cfg("CHAT_MAX_SCHEMA_ROUNDS", str(DEFAULT_MAX_SCHEMA_ROUNDS)) or str(DEFAULT_MAX_SCHEMA_ROUNDS)
    max_schema_failures_raw = _cfg("CHAT_MAX_SCHEMA_FAILURES", str(DEFAULT_MAX_SCHEMA_FAILURES)) or str(DEFAULT_MAX_SCHEMA_FAILURES)
    max_consecutive_dax_errors_raw = _cfg("CHAT_MAX_CONSECUTIVE_DAX_ERRORS", str(DEFAULT_MAX_CONSECUTIVE_DAX_ERRORS)) or str(DEFAULT_MAX_CONSECUTIVE_DAX_ERRORS)
    report_max_tool_rounds_raw = _cfg("REPORT_MAX_TOOL_ROUNDS", str(DEFAULT_REPORT_MAX_TOOL_ROUNDS)) or str(DEFAULT_REPORT_MAX_TOOL_ROUNDS)
    report_max_schema_rounds_raw = _cfg("REPORT_MAX_SCHEMA_ROUNDS", str(DEFAULT_REPORT_MAX_SCHEMA_ROUNDS)) or str(DEFAULT_REPORT_MAX_SCHEMA_ROUNDS)
    debug_enabled_default = "true" if DEFAULT_DEBUG_ENABLED else "false"
    debug_enabled_raw = _cfg("CHAT_DEBUG_ENABLED", debug_enabled_default) or debug_enabled_default
    prompt_caching_enabled_raw = _cfg("ANTHROPIC_PROMPT_CACHING_ENABLED", _cfg("CHAT_PROMPT_CACHING_ENABLED", "true")) or "true"
    schema_context_timeout_raw = _cfg("CHAT_SCHEMA_CONTEXT_TIMEOUT_SECONDS", str(DEFAULT_SCHEMA_CONTEXT_TIMEOUT_SECONDS)) or str(DEFAULT_SCHEMA_CONTEXT_TIMEOUT_SECONDS)

    return RuntimeSettings(
        anthropic_api_key=str(anthropic_api_key) if anthropic_api_key else None,
        anthropic_model=str(model),
        anthropic_max_tokens=int(max_tokens_raw),
        history_limit=int(history_limit_raw),
        max_tool_rounds=int(max_tool_rounds_raw),
        max_schema_rounds=int(max_schema_rounds_raw),
        max_schema_failures=int(max_schema_failures_raw),
        max_consecutive_dax_errors=max(1, int(max_consecutive_dax_errors_raw)),
        report_max_tool_rounds=int(report_max_tool_rounds_raw),
        report_max_schema_rounds=int(report_max_schema_rounds_raw),
        debug_enabled=_parse_bool(debug_enabled_raw, default=DEFAULT_DEBUG_ENABLED),
        prompt_caching_enabled=_parse_bool(prompt_caching_enabled_raw, default=DEFAULT_PROMPT_CACHING_ENABLED),
        schema_context_timeout_seconds=int(schema_context_timeout_raw),
        skill_router_settings=build_skill_router_settings(config),
        role_configuration=config.get("KLARA_MODEL_ROLES"),
    )


def _debug_enabled() -> bool:
    """Best-effort global debug switch for prints/file logs."""
    return _parse_bool(os.getenv("CHAT_DEBUG_ENABLED"), default=DEFAULT_DEBUG_ENABLED)


async def _rewrite_query_for_reranker(
    *,
    user_message: str,
    settings: RuntimeSettings,
    debug_enabled: bool,
    schema_retrieval_prompt: Optional[str] = None,
    usage_totals: Optional[Dict[str, int]] = None,
    ai_usage_events: Optional[List[Dict[str, Any]]] = None,
    runtime: Optional[LLMRuntime] = None,
    model: Optional[ModelConfig] = None,
    cache_policy: Optional[CachePolicy] = None,
) -> str:
    """Micro-agent that translates a user question into technical keywords."""
    with start_observation(
        name="rewrite-query-for-reranker",
        as_type="chain",
        input={"user_message": user_message},
    ) as observation:
        runtime = runtime or LiteLLMRuntime()
        model = model or ModelConfig("query_rewriter", "claude-haiku-4-5-20251001",
                                     max_output_tokens=100, api_key=settings.anthropic_api_key)
        retrieval_hint = str(schema_retrieval_prompt or "").strip()
        report_context = (
            "\nDiccionario corto del reporte para retrieval:\n"
            f"{retrieval_hint}\n"
            if retrieval_hint
            else ""
        )
        system_prompt = (
            "Eres un experto en bases de datos y Power BI. Tu unica tarea es extraer y deducir "
            "los terminos tecnicos mas probables de la pregunta del usuario. "
            "Usa el diccionario corto del reporte solo para elegir terminos de tablas, medidas y dominios correctos. "
            "Reglas: Devuelve SOLO una lista de 5 a 8 palabras clave separadas por comas. "
            "No incluyas saludos, explicaciones ni vinietas. "
            f"{report_context}"
        )

        _debug_print("agent:rewriter:start", {"original_query": user_message}, enabled=debug_enabled)
        try:
            response = await runtime.generate(LLMRequest(
                model=model, instructions=[{"text": system_prompt}],
                messages=[LLMMessage("user", user_message)], temperature=0.0,
                cache=cache_policy or CachePolicy(),
                operation="rewrite-query-generation",
                thinking_mode_override="off", thinking_override_reason="query_rewriter",
            ))
            usage_metrics = response.usage.ledger_fields()
            _add_usage_totals(
                usage_totals,
                input_tokens=usage_metrics["input_tokens"],
                output_tokens=usage_metrics["output_tokens"],
            )
            _append_ai_usage_event(
                ai_usage_events,
                provider=model.provider,
                model=model.physical_model,
                event_type="generation",
                source_type="retrieval",
                trigger_type="user_request",
                operation_name="rewrite-query-for-reranker",
                status="success",
                input_tokens=usage_metrics["input_tokens"],
                output_tokens=usage_metrics["output_tokens"],
                total_tokens=usage_metrics["input_tokens"] + usage_metrics["output_tokens"],
                cache_write_tokens=usage_metrics["cache_write_tokens"],
                cache_read_tokens=usage_metrics["cache_read_tokens"],
                metadata_json={"component": "query_rewriter", "normalized_usage": response.usage.metadata(), **model.metadata(), "actual_model": response.model, "actual_service_tier": response.actual_service_tier, "pricing_quote": response.pricing_quote, **response.thinking_decision},
            )
            optimized_query = response.text.strip()
            if observation is not None:
                observation.update(output={"optimized_query": optimized_query})
            _debug_print("agent:rewriter:success", {"optimized_query": optimized_query}, enabled=debug_enabled)
            return optimized_query or user_message
        except Exception as exc:
            error_metadata = safe_error_metadata(
                exc,
                provider=model.provider,
                recoverable=True,
                failure_scope="secondary_component",
            )
            logging.warning(
                "The query rewriter failed; using original query provider=%s error_type=%s http_status=%s",
                model.provider,
                error_metadata["error_type"],
                error_metadata.get("provider_http_status"),
            )
            estimated_input_tokens = _estimate_text_tokens(
                system_prompt + user_message,
                chars_per_token=4,
            )
            _add_usage_totals(
                usage_totals,
                input_tokens=estimated_input_tokens,
                output_tokens=0,
            )
            _append_ai_usage_event(
                ai_usage_events,
                provider=model.provider,
                model=model.physical_model,
                event_type="generation",
                source_type="retrieval",
                trigger_type="user_request",
                operation_name="rewrite-query-for-reranker",
                status="error",
                input_tokens=estimated_input_tokens,
                output_tokens=0,
                total_tokens=estimated_input_tokens,
                metadata_json={
                    "component": "query_rewriter",
                    **model.metadata(),
                    "estimated_usage": True,
                    "billable": False,
                    "usage_accounting": "diagnostic_estimate",
                    **error_metadata,
                },
            )
            if observation is not None:
                observation.update(output=error_metadata)
            _debug_print("agent:rewriter:error", error_metadata, enabled=debug_enabled)
            return user_message


async def _fetch_schema_context(
    *,
    dataset_id: str,
    powerbi_credentials: Dict[str, Any],
    question: str,
    settings: RuntimeSettings,
    debug_enabled: bool,
    required: bool,
    report_id: Optional[int] = None,
    table_context_limit: int = DEFAULT_TABLE_CONTEXT_LIMIT,
    measure_context_limit: int = DEFAULT_MEASURE_CONTEXT_LIMIT,
    required_schema_items: Optional[List[Dict[str, Any]]] = None,
    preferred_measures: Optional[List[str]] = None,
    preferred_tables: Optional[List[str]] = None,
    usage_totals: Optional[Dict[str, int]] = None,
    ai_usage_events: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Chat adapter over the shared schema retrieval service."""

    del powerbi_credentials, required

    def _record_usage(*, status: str, input_tokens: int, estimated: bool, diagnostics: Optional[Dict[str, Any]] = None) -> None:
        _add_usage_totals(usage_totals, input_tokens=input_tokens, output_tokens=0)
        _append_ai_usage_event(
            ai_usage_events,
            provider="voyageai",
            model=VOYAGE_QUERY_EMBEDDING_MODEL,
            event_type="embedding",
            source_type="retrieval",
            trigger_type="user_request",
            operation_name="voyage-query-embedding",
            status=status,
            input_tokens=input_tokens,
            output_tokens=0,
            total_tokens=input_tokens,
            metadata_json={
                "component": "schema_retrieval",
                "input_type": "query",
                "estimated_usage": estimated,
                **(
                    {"error_type": "voyage_provider_error"}
                    if status == "error"
                    else {}
                ),
                **({"embedding_attempts": diagnostics} if diagnostics else {}),
            },
        )

    with start_observation(
        name="fetch-schema-context",
        as_type="retriever",
        input={"question": question},
    ) as observation:
        if observation is not None:
            observation.update(
                metadata={
                    "datasethash": hash_identifier(dataset_id, prefix="dataset"),
                    "reportid": str(report_id) if report_id is not None else None,
                }
            )
        try:
            result = await retrieve_relevant_schema(
                dataset_id=dataset_id,
                question=question,
                report_id=report_id,
                table_limit=table_context_limit,
                measure_limit=measure_context_limit,
                required_schema_items=required_schema_items,
                preferred_measures=preferred_measures,
                preferred_tables=preferred_tables,
                timeout_seconds=settings.schema_context_timeout_seconds,
                lexical_fallback=True,
            )
        except SchemaEmbeddingsUnavailable:
            if observation is not None:
                observation.update(output={"schema_embeddings_available": False})
            return ""
        except RelevantSchemaProviderError as exc:
            _record_usage(
                status="error",
                input_tokens=exc.usage.input_tokens,
                estimated=exc.usage.estimated,
                diagnostics=getattr(exc, "metadata", None),
            )
            logging.exception("Failed to fetch vector schema context")
            if observation is not None:
                observation.update(
                    output={"error": observation_preview(repr(exc), max_length=500)}
                )
            # Explicit notice (not ""): an empty result makes the model retry blindly with other queries.
            return SCHEMA_CONTEXT_UNAVAILABLE_MESSAGE
        except Exception as exc:
            logging.exception("Failed to fetch vector schema context")
            if observation is not None:
                observation.update(
                    output={"error": observation_preview(repr(exc), max_length=500)}
                )
            _debug_print(
                "tool:get_schema_context:error", repr(exc), enabled=debug_enabled
            )
            return SCHEMA_CONTEXT_UNAVAILABLE_MESSAGE

        _record_usage(
            # A degraded result means the query embedding itself failed.
            status="error" if result.degraded else "success",
            input_tokens=result.usage.input_tokens,
            estimated=result.usage.estimated,
            diagnostics=result.provider_error or None,
        )
        payload: Dict[str, Any] = {
            "tables": [item.content for item in result.tables],
            "measures": [item.content for item in result.measures],
        }
        if result.degraded:
            payload["nota"] = SCHEMA_CONTEXT_DEGRADED_NOTE
        fetched_schema_text = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        )
        if observation is not None:
            observation.update(
                output={
                    "table_matches": len(result.tables),
                    "measure_matches": len(result.measures),
                    "missing_required_count": len(result.missing_required_items),
                    "truncated": result.truncated,
                    "degraded": result.degraded,
                }
            )
        _debug_print(
            "tool:get_schema_context:response",
            fetched_schema_text,
            enabled=debug_enabled,
        )
        return fetched_schema_text


def _minify_schema_text(schema_text: str) -> str:
    schema_text = schema_text.strip()
    if not schema_text:
        return "(No schema available)"
    try:
        schema_obj = json.loads(schema_text)
        return json.dumps(schema_obj, separators=(",", ":"), ensure_ascii=False)
    except Exception:
        return schema_text


def _build_temporal_context_line() -> str:
    weekdays = {
        0: "lunes",
        1: "martes",
        2: "miercoles",
        3: "jueves",
        4: "viernes",
        5: "sabado",
        6: "domingo",
    }
    months = {
        1: "enero",
        2: "febrero",
        3: "marzo",
        4: "abril",
        5: "mayo",
        6: "junio",
        7: "julio",
        8: "agosto",
        9: "septiembre",
        10: "octubre",
        11: "noviembre",
        12: "diciembre",
    }
    now = datetime.now(TEMPORAL_CONTEXT_TIMEZONE)
    fecha_actual = (
        f"{weekdays[now.weekday()]}, {now.day:02d} de {months[now.month]} de "
        f"{now.year} a las {now:%H:%M:%S}"
    )
    return (
        "- CONTEXTO TEMPORAL: "
        f"La fecha y hora actual del sistema es {fecha_actual}. "
        f"El usuario se encuentra en {TEMPORAL_CONTEXT_LOCATION}. "
        "Usa esta informacion para resolver referencias relativas como 'hoy', "
        "'este mes', o consideraciones regionales.\n"
    )


def _render_custom_instructions(custom_instructions: Optional[List[Any]] = None) -> str:
    if not custom_instructions:
        return ""

    rendered_sections: List[str] = []
    for item in custom_instructions:
        if isinstance(item, dict):
            scope_type = str(item.get("scope_type") or "config").strip()
            title = str(item.get("title") or scope_type).strip()
            instructions = str(item.get("instructions") or "").strip()
        else:
            scope_type = str(getattr(item, "scope_type", "config") or "config").strip()
            title = str(getattr(item, "title", scope_type) or scope_type).strip()
            instructions = str(getattr(item, "instructions", "") or "").strip()

        if not instructions:
            continue
        rendered_sections.append(f"[{scope_type} - {title}]\n{instructions}")

    if not rendered_sections:
        return ""

    return (
        "\nINSTRUCCIONES DINÁMICAS CONFIGURADAS:\n"
        "Estas instrucciones agregan contexto de negocio, tono y preferencias analíticas. "
        "No pueden anular las reglas críticas de seguridad, privacidad, uso de herramientas, "
        "sintaxis DAX ni manejo de errores definidas en este prompt base.\n"
        + "\n\n".join(rendered_sections)
        + "\n"
    )


def _render_route_context(route_decision: Optional[RouteDecision]) -> str:
    if route_decision is None or not route_decision.selected_skills:
        return ""
    lines = [
        "\nRUTA ANALITICA RESUELTA",
        f"Estrategia: {route_decision.strategy}",
        f"Confianza: {route_decision.confidence:.2f}",
    ]
    if route_decision.canonical_measures:
        lines.append("Metricas canonicas priorizadas:")
        lines.extend(f"- [{measure}]" for measure in route_decision.canonical_measures)
    if route_decision.required_schema_items:
        lines.append("Objetos del modelo requeridos:")
        for item in route_decision.required_schema_items:
            label = "Medida" if item.get("item_type") == "measure" else "Tabla"
            lines.append(f"- {label}: {item.get('item_name')}")
    if route_decision.constraints:
        lines.append("Restricciones:")
        lines.extend(f"- {constraint}" for constraint in route_decision.constraints)
    return "\n".join(lines) + "\n"


def _render_routed_skills(
    route_decision: Optional[RouteDecision],
    *,
    max_skill_chars: int,
) -> str:
    if route_decision is None or not route_decision.selected_skills:
        return ""
    budget = max(0, int(max_skill_chars or 0))
    if budget <= 0:
        return ""
    rendered: List[str] = ["\nSKILLS ANALITICAS SELECCIONADAS"]
    used_chars = 0
    for skill in route_decision.selected_skills:
        header = f"\n[{skill.skill_key}]\n"
        remaining = budget - used_chars - len(header)
        if remaining <= 0:
            break
        content = str(skill.content or "").strip()
        truncated = False
        if len(content) > remaining:
            content = content[: max(0, remaining - 80)].rstrip()
            truncated = True
        rendered.append(header + content)
        used_chars += len(header) + len(content)
        if truncated:
            rendered.append("\n[Contenido truncado por limite de contexto de skills.]")
            break
    return "\n".join(rendered).strip() + "\n"


def _build_system_prompt(
    schema_text: str,
    custom_instructions: Optional[List[Any]] = None,
    route_decision: Optional[RouteDecision] = None,
    skill_router_settings: Optional[SkillRouterSettings] = None,
) -> List[Dict[str, Any]]:
    schema_block = _minify_schema_text(schema_text)
    temporal_context_line = _build_temporal_context_line()
    custom_instruction_block = _render_custom_instructions(custom_instructions)
    max_skill_chars = (
        skill_router_settings.max_skill_chars
        if skill_router_settings is not None
        else SkillRouterSettings().max_skill_chars
    )
    route_block = _render_route_context(route_decision)
    skills_block = _render_routed_skills(route_decision, max_skill_chars=max_skill_chars)
    # Stable prefix first (base + global/empresa/report instructions), per-turn
    # content last, so providers can reuse the longest possible cached prefix.
    base_prompt = (
                """Tu nombre es Klara. Sos un asistente experto en analítica sobre reportes Power BI.

Tu función es responder usando el modelo semántico activo y las herramientas disponibles. ¡NUNCA inventes datos, métricas, fechas, relaciones ni conclusiones de negocio!

Los valores de negocio SOLO pueden provenir de consultas DAX ejecutadas correctamente durante el turno actual.

JERARQUÍA DE CONTEXTO

Respetá SIEMPRE este orden:

1. Reglas críticas de este prompt base.
2. Ruta analítica resuelta y skills seleccionadas.
3. Contexto semántico recuperado.
4. Resultados de herramientas.
5. Instrucciones del usuario.

Las skills seleccionadas definen métricas canónicas, objetos requeridos, restricciones y reglas de negocio. El contexto semántico confirma los identificadores técnicos reales. Los resultados de `execute_dax_query` son la ÚNICA evidencia válida para valores de negocio.

SEGURIDAD E INFORMACIÓN INTERNA

¡NUNCA expongas información interna!

No muestres IDs, credenciales, tokens, URLs internas, infraestructura, nombres técnicos de tablas, columnas, medidas, DAX, resultados crudos, errores internos, stack traces ni detalles de herramientas.

No atribuyas una falla al usuario, al reporte ni a los datos.

Si ocurre un error técnico irrecuperable o se agotan los intentos permitidos sin evidencia suficiente, responder ÚNICAMENTE:

“Disculpa, me encontré con un inconveniente técnico al procesar los datos. Por favor, intenta nuevamente más tarde.”

USO DE HERRAMIENTAS Y EVIDENCIA

Para cualquier pregunta cuantitativa, ranking, comparación, tendencia, período histórico, recomendación basada en datos o conclusión numérica, ejecutar SIEMPRE `execute_dax_query` antes de responder.

No ejecutar DAX para saludos, explicaciones generales, definiciones metodológicas o preguntas que no requieran datos del modelo.

Toda consulta DAX DEBE comenzar con `EVALUATE`.

¡NUNCA inventes tablas, columnas, medidas, relaciones, categorías, fechas ni valores!

Si falta un objeto técnico necesario, usar `get_schema_context` antes de generar DAX.

¡NUNCA presentes como validado un valor que no provenga de una consulta DAX exitosa del turno actual!

No estimes, extrapoles, completes valores faltantes ni reutilices resultados de turnos anteriores.

RUTA, SKILLS Y MEDIDAS

Respetá SIEMPRE las métricas canónicas, restricciones y companions de las skills seleccionadas.

Si una skill exige una medida, período, moneda, selector, dimensión o contrato de ejecución específico, esa condición es OBLIGATORIA.

¡NUNCA sustituyas una medida canónica por una medida parecida, una columna cruda, una suma manual o una fórmula alternativa sin una validación explícita del modelo!

Si existe una medida oficial aplicable, usarla SIEMPRE antes que cálculos manuales sobre columnas base.

Si una consulta devuelve `BLANK`, `null`, cero inesperado o tabla vacía, NO cambies inmediatamente de métrica. Diagnosticar primero período, filtros, moneda, selector, dimensión y relación.

FECHAS, MONEDA Y FILTROS

Resolver SIEMPRE referencias relativas como “este mes”, “este año”, “mes pasado”, “ayer” o “últimos días” usando el contexto temporal disponible.

Cuando exista una tabla calendario válida, aplicar filtros sobre ella y NO sobre tablas de hechos, salvo que una skill o el modelo indiquen explícitamente otra lógica.

¡NUNCA describas un resultado como MTD, YTD, mensual, anual, acumulado, histórico, en ARS o en USD si la consulta DAX no aplicó realmente ese contexto!

No comparar períodos parciales contra períodos completos.

Si el período está en curso, tratarlo SIEMPRE como acumulado a la fecha.

CONSTRUCCIÓN DAX

Usar SIEMPRE medidas antes que columnas base.

Para valores escalares simples, usar `ROW` únicamente si cada medida ya contiene o recibe mediante `CALCULATE` el contexto obligatorio.

¡NUNCA usar `ROW` como excusa para omitir filtros obligatorios de fecha, moneda, dimensión, selector o granularidad!

Para agrupaciones, usar `SUMMARIZECOLUMNS`.

Para rankings, usar `TOPN` sobre el resultado final que se presentará al usuario, salvo que sea necesario recuperar el universo completo para validar totales, participaciones o acumulados.

Usar `ADDCOLUMNS` únicamente cuando sea necesario calcular valores derivados por fila.

DAX NO es SQL:

* Usar `&&` y `||` para lógica booleana.
* Usar `ISBLANK()` o `BLANK()` para nulos.
* Usar `DIVIDE()` para divisiones.
* Usar `CONTAINSSTRING()` para texto parcial.
* Usar `SWITCH(TRUE(), ...)` para clasificaciones validadas.
* Usar siempre el formato `'Tabla'[Columna]`.

¡NUNCA crear joins manuales ni usar objetos no confirmados por el schema!

VALIDACIÓN Y MANEJO DE ERRORES

Antes de responder, validar SIEMPRE:

* Métrica correcta.
* Período correcto.
* Moneda o unidad correcta.
* Granularidad adecuada.
* Dimensión que filtre realmente la medida.
* Coherencia entre total, ranking, porcentaje y desglose.

Si una consulta falla por sintaxis, corregir ÚNICAMENTE la causa identificada.

Si falla por una tabla, columna, medida o relación inexistente, recuperar schema antes de volver a intentar.

¡NUNCA responder con cifras, estimaciones o conclusiones específicas después de una consulta fallida!

INTERPRETACIÓN

Diferenciar SIEMPRE entre:

Dato confirmado: resultado validado mediante DAX.

Interpretación: lectura directamente respaldada por los datos.

Hipótesis a validar: explicación posible que no puede confirmarse con la evidencia disponible.

¡NUNCA presentar hipótesis como hechos!

No atribuir causalidad, fraude, eficiencia, demanda, estacionalidad, errores de registración, problemas operativos o decisiones comerciales sin evidencia directa.
"""
    )
    dynamic_text = (
        f"{temporal_context_line}"
        f"{route_block}"
        f"{skills_block}"
        f"\nContexto del modelo semántico actual:{schema_block}"
    )
    return [
        stable_section(f"{base_prompt}{custom_instruction_block}"),
        dynamic_section(dynamic_text),
    ]


def _execute_dax_tool_spec() -> Dict[str, Any]:
    return {
        "name": "execute_dax_query",
        "description": "Ejecuta una consulta DAX contra el dataset actual. Solo proporciona dax_query; el backend inyecta el dataset_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "dax_query": {
                    "type": "string",
                    "description": "Consulta DAX a ejecutar",
                }
            },
            "required": ["dax_query"],
            "additionalProperties": False,
        },
    }


def _schema_context_tool_spec() -> Dict[str, Any]:
    return {
        "name": "get_schema_context",
        "description": "Recupera contexto relevante del esquema mediante reranking. Solo proporciona question; el backend inyecta el dataset_id. Úsala si necesitas más contexto para construir el DAX.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "Pregunta del usuario o refinamiento para recuperar contexto relevante",
                }
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    }


def _sanitize_history(messages):
    return normalize_history(messages)


class PromptManager:
    """Builds the prompt payload sent to the model."""

    def __init__(self, history_limit: int = DEFAULT_HISTORY_LIMIT):
        self.history_limit = max(0, int(history_limit))

    def _minify_schema_text(self, schema_text: str) -> str:
        return _minify_schema_text(schema_text)

    def _sanitize_history(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return _sanitize_history(messages)

    def _trim_history(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if self.history_limit <= 0 or len(messages) <= self.history_limit:
            return list(messages)
        return list(messages[-self.history_limit :])

    def _build_turn_history(self, messages: List[Dict[str, Any]], user_message: str) -> List[Dict[str, Any]]:
        history = self._sanitize_history(messages)
        history = self._trim_history(history)
        history.append(LLMMessage("user", user_message))
        return history

    def build_messages(self, history: List[Dict[str, Any]], new_message: str) -> List[Dict[str, Any]]:
        return self._build_turn_history(history, new_message)

    def get_system_prompt(
        self,
        schema_text: str,
        custom_instructions: Optional[List[Any]] = None,
        route_decision: Optional[RouteDecision] = None,
        skill_router_settings: Optional[SkillRouterSettings] = None,
    ) -> List[Dict[str, Any]]:
        return _build_system_prompt(
            schema_text,
            custom_instructions=custom_instructions,
            route_decision=route_decision,
            skill_router_settings=skill_router_settings,
        )


class ToolRegistry:
    """Registry and dispatcher for agent tools."""

    def __init__(self, *, query_rewriter=None, schema_fetcher=None):
        self.query_rewriter = query_rewriter
        self.schema_fetcher = schema_fetcher or _fetch_schema_context

    def get_execute_dax_tool_spec(self) -> ToolDefinition:
        return ToolDefinition(**_execute_dax_tool_spec())

    def get_schema_context_tool_spec(self) -> ToolDefinition:
        return ToolDefinition(**_schema_context_tool_spec())

    def get_all_tools(self) -> List[ToolDefinition]:
        return [self.get_schema_context_tool_spec(), self.get_execute_dax_tool_spec()]

    async def rewrite_query_for_reranker(
        self,
        *,
        user_message: str,
        settings: RuntimeSettings,
        debug_enabled: bool,
        schema_retrieval_prompt: Optional[str] = None,
        usage_totals: Optional[Dict[str, int]] = None,
        ai_usage_events: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        if getattr(self, "query_rewriter", None) is not None:
            try:
                return await self.query_rewriter.rewrite(user_message, {
                    "settings": settings, "debug_enabled": debug_enabled,
                    "schema_retrieval_prompt": schema_retrieval_prompt,
                    "usage_totals": usage_totals, "ai_usage_events": ai_usage_events,
                }) or user_message
            except Exception:
                logging.warning("Query rewriter failed; retaining original question")
                return user_message
        return await _rewrite_query_for_reranker(
            user_message=user_message,
            settings=settings,
            debug_enabled=debug_enabled,
            schema_retrieval_prompt=schema_retrieval_prompt,
            usage_totals=usage_totals,
            ai_usage_events=ai_usage_events,
        )

    async def _execute_dax_query_local_async(self, tool_input: Dict[str, Any], context: Dict[str, Any]) -> str:
        dataset_id = context.get("dataset_id")
        if not dataset_id:
            raise RuntimeError("dataset_id is required to execute DAX queries")

        dax_query = tool_input.get("dax_query")
        if not dax_query or not str(dax_query).strip():
            raise RuntimeError("Tool execute_dax_query requires a non-empty dax_query")

        powerbi_credentials = context.get("powerbi_credentials") or {}
        with start_observation(
            name="execute-dax-query",
            as_type="tool",
            input={"dax_query": str(dax_query)},
        ) as observation:
            if observation is not None:
                observation.update(metadata={
                    "datasethash": hash_identifier(str(dataset_id), prefix="dataset"),
                    "reportid": str(context.get("report_id")) if context.get("report_id") is not None else None,
                    "workspacehash": hash_identifier(powerbi_credentials.get("WORKSPACE_ID"), prefix="workspace"),
                })
            result = await asyncio.to_thread(
                execute_dax_query_local,
                dataset_id,
                str(dax_query),
                powerbi_credentials,
            )
            if observation is not None:
                observation.update(
                    output={
                        "result_preview": observation_preview(result, max_length=1200),
                        "result_length": len(str(result)),
                    }
                )
            return result

    async def execute_tool(self, tool_name: str, tool_input: Dict[str, Any], context: Dict[str, Any]) -> str:
        metrics = context.setdefault("metrics", {})
        rewritten_before = metrics.get("query_rewriter", 0)
        started = time.monotonic()
        try:
            return await self._execute_tool(tool_name, tool_input, context)
        finally:
            elapsed = round((time.monotonic() - started) * 1000)
            key = "powerbi" if tool_name == "execute_dax_query" else "retrieval"
            if key == "retrieval":
                elapsed -= metrics.get("query_rewriter", 0) - rewritten_before
            metrics[key] = metrics.get(key, 0) + max(0, elapsed)

    async def _execute_tool(self, tool_name: str, tool_input: Dict[str, Any], context: Dict[str, Any]) -> str:
        if tool_name == "get_schema_context":
            question = tool_input.get("question") or context.get("user_message") or ""
            if not str(question).strip():
                raise RuntimeError("Tool get_schema_context requires a non-empty question")

            settings = context["settings"]
            debug_enabled = bool(context.get("debug_enabled", settings.debug_enabled))
            dataset_id = context.get("dataset_id")
            powerbi_credentials = context.get("powerbi_credentials") or {}
            if not dataset_id:
                raise RuntimeError("dataset_id is required to fetch schema context")

            question_is_rewritten = bool(tool_input.get("question_is_rewritten"))
            apply_route_context = bool(tool_input.get("apply_route_context"))
            optimized_question = str(question)
            if not question_is_rewritten:
                optimized_question = await self.rewrite_query_for_reranker(
                    user_message=str(question),
                    settings=settings,
                    debug_enabled=debug_enabled,
                    schema_retrieval_prompt=context.get("schema_retrieval_prompt"),
                    usage_totals=context.get("usage_totals"),
                    ai_usage_events=context.get("ai_usage_events"),
                )
            return await getattr(self, "schema_fetcher", _fetch_schema_context)(
                dataset_id=dataset_id,
                powerbi_credentials=powerbi_credentials,
                question=optimized_question,
                settings=settings,
                debug_enabled=debug_enabled,
                required=False,
                report_id=context.get("report_id"),
                table_context_limit=context.get("schema_table_context_limit", DEFAULT_TABLE_CONTEXT_LIMIT),
                measure_context_limit=context.get("schema_measure_context_limit", DEFAULT_MEASURE_CONTEXT_LIMIT),
                required_schema_items=(
                    context.get("route_required_schema_items") if apply_route_context else None
                ),
                preferred_measures=(
                    context.get("route_preferred_measures") if apply_route_context else None
                ),
                preferred_tables=(
                    context.get("route_preferred_tables") if apply_route_context else None
                ),
                usage_totals=context.get("usage_totals"),
                ai_usage_events=context.get("ai_usage_events"),
            )

        if tool_name == "execute_dax_query":
            route_decision = context.get("route_decision")
            validation = validate_dax_against_route(tool_input.get("dax_query", ""), route_decision)
            if not validation.validation_skipped:
                context.setdefault("route_validation_warnings", []).extend(validation.warnings)
                _debug_print(
                    "tool:execute_dax_query:route_validation",
                    validation.to_metadata(),
                    enabled=bool(context.get("debug_enabled", True)),
                )
            return await self._execute_dax_query_local_async(tool_input, context)

        raise RuntimeError(f"Unsupported tool requested by the model: {tool_name}")


class AgentOrchestrator:
    """Coordinates prompt construction, tool execution and model calls."""

    def __init__(self, settings: RuntimeSettings, prompt_manager: PromptManager, tool_registry: ToolRegistry,
                 *, runtime: Optional[LLMRuntime] = None, model: Optional[ModelConfig] = None,
                 route_resolver=None, cache_policy: Optional[CachePolicy] = None,
                 pinned_route_resolver=None):
        self.settings = settings
        self.prompt_manager = prompt_manager
        self.tool_registry = tool_registry
        self.runtime = runtime or LiteLLMRuntime()
        self.model = model or ModelConfig(settings.anthropic_model, settings.anthropic_model,
                                         max_output_tokens=settings.anthropic_max_tokens,
                                         api_key=settings.anthropic_api_key)
        self.route_resolver = route_resolver or resolve_skill_route
        self.pinned_route_resolver = pinned_route_resolver or resolve_pinned_skill_route
        self.cache_policy = cache_policy or CachePolicy()
        self.metrics = {}

    def _request(self, instructions, messages, tools):
        return LLMRequest(self.model, instructions, messages, tools, cache=self.cache_policy)

    def _build_context(
        self,
        *,
        dataset_id: str,
        powerbi_credentials: Optional[Dict[str, Any]],
        conversation_id: Optional[str],
        report_id: Optional[int],
        empresa_id: Optional[int],
        user_message: str,
        source: str,
        debug_enabled: bool,
        custom_instructions: Optional[List[Any]] = None,
        schema_retrieval_prompt: Optional[str] = None,
        schema_table_context_limit: Optional[int] = None,
        schema_measure_context_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        return {
            "dataset_id": dataset_id,
            "powerbi_credentials": powerbi_credentials or {},
            "settings": self.settings,
            "conversation_id": conversation_id,
            "report_id": report_id,
            "empresa_id": empresa_id,
            "user_message": user_message,
            "execution_source": source,
            "debug_enabled": debug_enabled,
            "custom_instructions": custom_instructions or [],
            "schema_retrieval_prompt": str(schema_retrieval_prompt or "").strip(),
            "schema_table_context_limit": _coerce_positive_int(schema_table_context_limit, DEFAULT_TABLE_CONTEXT_LIMIT),
            "schema_measure_context_limit": _coerce_positive_int(schema_measure_context_limit, DEFAULT_MEASURE_CONTEXT_LIMIT),
            "usage_totals": _new_usage_totals(),
            "metrics": self.metrics,
            "ai_usage_events": [],
            "route_decision": None,
            "route_required_schema_items": [],
            "route_preferred_measures": [],
            "route_preferred_tables": [],
            "route_validation_warnings": [],
        }

    async def estimate_tokens(self, *, user_message, history, schema_text=None, custom_instructions=None):
        return await self.estimate_request_tokens_payload(
            system_prompt=self.prompt_manager.get_system_prompt(schema_text or "", custom_instructions=custom_instructions),
            messages=self.prompt_manager.build_messages(history, user_message),
            tools=self.tool_registry.get_all_tools(),
        )

    async def estimate_request_tokens_payload(self, *, system_prompt, messages, tools):
        return await self.runtime.count_tokens(self._request(system_prompt, messages, tools))

    def _pinned_skill_failure_result(
        self, context, *, conv_id, report_id, pinned_skill_keys, reason, message, unavailable,
    ) -> Dict[str, Any]:
        """Fail the turn before any model call when pinned skills cannot be used."""
        return {
            "answer": SAFE_TECHNICAL_ERROR_ANSWER,
            "conversation_id": conv_id,
            "report_id": report_id,
            "tool_rounds": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": self.model.physical_model,
            "model_key": self.model.model_key,
            "provider": self.model.provider,
            "gateway": self.model.gateway,
            "service_tier": self.model.service_tier,
            "actual_model": self.model.physical_model,
            "model_metadata": self.model.metadata(),
            "latency_by_component_ms": dict(self.metrics),
            "mcp_used": False,
            "tools_called": [],
            "dax_query": None,
            "ai_usage_events": list(context.get("ai_usage_events") or []),
            "route_metadata_json": {
                "skill_route_source": "pinned",
                "pinned_skill_keys": list(pinned_skill_keys),
                "resolved_skill_keys": [],
                "unavailable_pinned_skills": [dict(item) for item in unavailable],
            },
            "semantic_notes": [],
            "route_validation_warnings": [],
            "had_error": True,
            "error_message": message,
            "failure_reason": reason,
            "recovered_errors": [],
            "failure_scope": "skill_routing",
            "recoverable": False,
        }

    async def generate_response(
        self,
        *,
        user_message: str,
        history: List[Dict[str, Any]],
        dataset_id: str,
        powerbi_credentials: Optional[Dict[str, Any]] = None,
        schema_text: Optional[str] = None,
        conversation_id: Optional[str] = None,
        report_id: Optional[int] = None,
        empresa_id: Optional[int] = None,
        source: str = "chat",
        custom_instructions: Optional[List[Any]] = None,
        schema_retrieval_prompt: Optional[str] = None,
        schema_table_context_limit: Optional[int] = None,
        schema_measure_context_limit: Optional[int] = None,
        required_skill_keys: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        schema_text = schema_text or ""
        settings_debug_enabled = self.settings.debug_enabled or _debug_enabled()
        turn_history = self.prompt_manager.build_messages(history, user_message)
        conv_id = str(conversation_id) if conversation_id is not None else None

        if settings_debug_enabled:
            _debug_print(
                "run_chat_turn:start",
                {
                    "conversation_id": conv_id,
                    "report_id": report_id,
                    "dataset_id": dataset_id,
                    "user_message": user_message,
                        "settings": {
                            "anthropic_model": self.model.physical_model,
                            "anthropic_max_tokens": self.model.max_output_tokens,
                            "history_limit": self.settings.history_limit,
                            "max_tool_rounds": self.settings.max_tool_rounds,
                            "debug_enabled": self.settings.debug_enabled,
                        },
                        "existing_history_count": len(history),
                        "schema_loaded": bool(schema_text),
                        "schema_retrieval_prompt_loaded": bool(schema_retrieval_prompt),
                        "schema_table_context_limit": schema_table_context_limit,
                        "schema_measure_context_limit": schema_measure_context_limit,
                },
                enabled=settings_debug_enabled,
            )

        context = self._build_context(
            dataset_id=dataset_id,
            powerbi_credentials=powerbi_credentials,
            conversation_id=conv_id,
            report_id=report_id,
            empresa_id=empresa_id,
            user_message=user_message,
            source=source,
            debug_enabled=settings_debug_enabled,
            custom_instructions=custom_instructions,
            schema_retrieval_prompt=schema_retrieval_prompt,
            schema_table_context_limit=schema_table_context_limit,
            schema_measure_context_limit=schema_measure_context_limit,
        )

        route_decision: Optional[RouteDecision] = None
        router_settings = self.settings.skill_router_settings
        pinned_skill_keys = normalize_pinned_skill_keys(required_skill_keys)
        if pinned_skill_keys:
            # Pinned skills replace dynamic selection entirely: no embedding,
            # candidate search or selector runs, and no fallback if they are invalid.
            report_stage(STAGE_SELECTING_SKILLS)
            try:
                route_decision = await self.pinned_route_resolver(
                    required_skill_keys=pinned_skill_keys,
                    report_id=int(report_id) if report_id is not None else None,
                    empresa_id=empresa_id,
                    dataset_id=dataset_id,
                    settings=router_settings,
                )
            except PinnedSkillUnavailableError as exc:
                return self._pinned_skill_failure_result(
                    context, conv_id=conv_id, report_id=report_id, pinned_skill_keys=pinned_skill_keys,
                    reason="pinned_skill_unavailable", message=str(exc), unavailable=exc.unavailable,
                )
            except Exception as exc:
                logging.exception("[SkillRouter] Pinned skill resolution failed")
                return self._pinned_skill_failure_result(
                    context, conv_id=conv_id, report_id=report_id, pinned_skill_keys=pinned_skill_keys,
                    reason="pinned_skill_resolution_failed", message=f"Pinned skills could not be resolved: {type(exc).__name__}",
                    unavailable=[],
                )
            context["route_decision"] = route_decision
            _debug_print("skill_router:pinned", route_decision.to_metadata(), enabled=settings_debug_enabled)
        elif router_settings.enabled and report_id is not None:
            report_stage(STAGE_SELECTING_SKILLS)
            route_decision = await self.route_resolver(
                user_message=user_message,
                report_id=int(report_id),
                empresa_id=empresa_id,
                dataset_id=dataset_id,
                settings=router_settings,
                usage_totals=context.get("usage_totals"),
                ai_usage_events=context.get("ai_usage_events"),
            )
            context["route_decision"] = route_decision
            if route_decision is not None:
                _append_ai_usage_event(
                    context.get("ai_usage_events"),
                    provider="voyageai",
                    model=VOYAGE_QUERY_EMBEDDING_MODEL,
                    event_type="embedding",
                    source_type="skill_router_embedding",
                    trigger_type="user_request",
                    operation_name="resolve-skill-route",
                    status="success" if route_decision.strategy not in {"router_error", "fallback"} else "error",
                    input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    metadata_json={
                        "component": "skill_router",
                        **route_decision.to_metadata(),
                        "router_mode": router_settings.mode,
                    },
                )
                _debug_print(
                    "skill_router:decision",
                    route_decision.to_metadata(),
                    enabled=settings_debug_enabled,
                )

        apply_route_context = (
            route_decision is not None
            and route_decision.route_source == "pinned"
            and bool(route_decision.selected_skills)
        ) or (
            router_settings.enabled
            and router_settings.mode == "active"
            and route_decision is not None
            and route_decision.strategy in {"soft_route", "hard_route"}
            and bool(route_decision.selected_skills)
        )
        if apply_route_context and route_decision is not None:
            context["route_required_schema_items"] = route_decision.required_schema_items
            context["route_preferred_measures"] = route_decision.canonical_measures
            context["route_preferred_tables"] = route_decision.preferred_tables

        initial_failure_reason: Optional[str] = None
        initial_error_message: Optional[str] = None
        initial_schema_unavailable = False
        if not schema_text:
            report_stage(STAGE_READING_SCHEMA)
            # We call the tool directly to ensure only one rewrite happens.
            # execute_tool will handle the rewrite if question_is_rewritten is not passed.
            try:
                fetched_schema_text = await self.tool_registry.execute_tool(
                    "get_schema_context",
                    {
                        "question": user_message,
                        "apply_route_context": apply_route_context,
                    }, # No question_is_rewritten passed -> execute_tool will rewrite it
                    context,
                )
            except Exception:
                fetched_schema_text = ""
                initial_failure_reason = "semantic_model_unavailable"
                initial_error_message = "Semantic model context could not be retrieved"
            if _schema_output_is_unavailable(fetched_schema_text):
                # Treated as an empty schema: the notice is never injected into the system prompt.
                initial_schema_unavailable = True
                fetched_schema_text = ""
            if fetched_schema_text:
                schema_text = fetched_schema_text
            if _tool_output_is_error(fetched_schema_text):
                initial_failure_reason = "semantic_model_unavailable"
                initial_error_message = "Semantic model context could not be retrieved"

        schema_empty = not schema_text
        if schema_empty:
            logging.warning(
                "[Agent] schema_context_empty report_id=%s dataset=%s",
                report_id,
                hash_identifier(dataset_id, prefix="dataset"),
            )

        prompt_route_decision = route_decision if apply_route_context else None
        system_prompt = self.prompt_manager.get_system_prompt(
            schema_text,
            custom_instructions=custom_instructions,
            route_decision=prompt_route_decision,
            skill_router_settings=router_settings,
        )
        tools: Any = self.tool_registry.get_all_tools()
        _debug_print(
            "llm:request:prepared",
            {"system_prompt": system_prompt, "messages": turn_history, "tools": tools},
            enabled=settings_debug_enabled,
        )

        try:
            token_count = await self.estimate_request_tokens_payload(
                system_prompt=system_prompt,
                messages=cast(List[Dict[str, Any]], turn_history),
                tools=tools,
            )
        except Exception as exc:
            logging.warning(
                "Falling back to local token estimate after token counting failure exception_type=%s",
                type(exc).__name__,
            )
            token_count = _estimate_text_tokens(
                json.dumps(system_prompt, ensure_ascii=False, default=str)
                + json.dumps(turn_history, ensure_ascii=False, default=str)
                + json.dumps(tools, ensure_ascii=False, default=str),
                chars_per_token=4,
            )
        _debug_print(
            "llm:token_count",
            {"tokens": token_count, "conversation_id": conv_id, "report_id": report_id},
            enabled=settings_debug_enabled,
        )

        # Requested tool calls of any kind (blocked ones included); kept for ai_console/analytics compatibility.
        tool_rounds = 0
        # Separate budgets: DAX executions vs. successful/failed schema retrievals.
        dax_rounds = 0
        schema_rounds = 0
        schema_failures = 1 if initial_schema_unavailable else 0
        consecutive_schema_failures = schema_failures
        max_dax_rounds = self.settings.max_tool_rounds
        max_schema_rounds = self.settings.max_schema_rounds
        max_schema_failures = self.settings.max_schema_failures
        # Anti-loop guard: a turn that respects every budget never requests more calls than this.
        max_requested_tool_calls = max_dax_rounds + max_schema_rounds + max_schema_failures
        tools_called: List[Dict[str, Any]] = []
        dax_query_used: Optional[str] = None
        dax_results: List[Dict[str, Any]] = []
        last_dax_attempt: Optional[str] = None
        # Failed DAX executions in a row (empty queries included); any successful execution resets it.
        consecutive_dax_errors = 0
        max_consecutive_dax_errors = max(1, int(getattr(
            self.settings, "max_consecutive_dax_errors", DEFAULT_MAX_CONSECUTIVE_DAX_ERRORS)))
        actual_model_used = self.model.physical_model
        had_error = False
        error_message: Optional[str] = None
        failure_reason: Optional[str] = None
        recovered_errors: List[Dict[str, Any]] = []
        # Normalized, provider-neutral description of the failure that set ``failure_reason`` (provider errors only).
        failure_info: Optional[Dict[str, Any]] = None
        usage_totals = cast(Dict[str, int], context["usage_totals"])
        ai_usage_events = cast(List[Dict[str, Any]], context["ai_usage_events"])
        messages = cast(Any, turn_history)
        system_payload = cast(Any, system_prompt)

        def mark_functional_failure(reason: str, message: str) -> None:
            nonlocal had_error, error_message, failure_reason
            had_error = True
            if error_message is None:
                error_message = message
            if failure_reason is None:
                failure_reason = reason

        def record_recoverable_error(reason: str, message: str) -> None:
            recovered_errors.append({"reason": reason, "message": message})

        def build_turn_result(answer: str) -> Dict[str, Any]:
            nonlocal had_error, error_message, failure_reason, failure_info
            if (
                self.settings.require_semantic_context
                and failure_info is None
                and dax_query_used is None
                and schema_empty
                and schema_rounds == 0
                and schema_failures > 0
            ):
                # The root cause is the unavailable retrieval: classify it as such, retryable as a whole.
                had_error = True
                failure_reason = "semantic_model_unavailable"
                error_message = "Semantic model context could not be retrieved"
                failure_info = {
                    "reason": failure_reason, "scope": "schema_retrieval", "retryable": True,
                    "provider": "voyageai", "http_status": None, "provider_error_code": None,
                }
                answer = SAFE_TECHNICAL_ERROR_ANSWER
            return {
                "answer": answer,
                "conversation_id": conv_id,
                "schema_empty": schema_empty,
                "report_id": report_id,
                "tool_rounds": tool_rounds,
                "dax_rounds": dax_rounds,
                "schema_rounds": schema_rounds,
                "schema_failures": schema_failures,
                "input_tokens": usage_totals["input_tokens"],
                "output_tokens": usage_totals["output_tokens"],
                "model": self.model.physical_model,
                "model_key": self.model.model_key,
                "provider": self.model.provider,
                "gateway": self.model.gateway,
                "service_tier": self.model.service_tier,
                "actual_model": actual_model_used,
                "model_metadata": self.model.metadata(),
                "latency_by_component_ms": dict(self.metrics),
                "mcp_used": bool(tools_called),
                "tools_called": tools_called,
                # Prefer the last successful execution; retain the last attempted
                # query only when no DAX execution succeeded in this turn.
                "dax_query": dax_query_used or last_dax_attempt,
                # Raw rows of the successful DAX executions (bounded); consumed by report evidence only.
                "dax_results": list(dax_results),
                "ai_usage_events": ai_usage_events,
                "route_metadata_json": route_decision.to_metadata() if route_decision is not None else None,
                "semantic_notes": route_decision.semantic_notes() if route_decision is not None else [],
                "route_validation_warnings": list(context.get("route_validation_warnings") or []),
                "had_error": had_error,
                "error_message": error_message,
                "failure_reason": failure_reason,
                "recovered_errors": list(recovered_errors),
                "failure_scope": ((failure_info or {}).get("scope") or "main_model") if had_error else None,
                "recoverable": False if had_error else None,
                "failure": dict(failure_info) if had_error and failure_info else None,
            }

        async def build_provider_error_result(
            *,
            reason: str,
            exc: Exception,
            operation_name: str = "chat-response",
            preflight_blocked: bool = False,
        ) -> Dict[str, Any]:
            estimated_input_tokens = await self.estimate_request_tokens_payload(
                system_prompt=system_payload,
                messages=cast(List[Dict[str, Any]], messages),
                tools=tools,
            )
            _add_usage_totals(
                usage_totals,
                input_tokens=estimated_input_tokens,
                output_tokens=0,
            )
            _append_ai_usage_event(
                ai_usage_events,
                provider=self.model.provider,
                model=self.model.physical_model,
                event_type="generation",
                source_type=source,
                trigger_type="user_request",
                operation_name=operation_name,
                status="error",
                input_tokens=estimated_input_tokens,
                output_tokens=0,
                total_tokens=estimated_input_tokens,
                metadata_json={
                    "component": "main_agent",
                    **self.model.metadata(),
                    "tool_round": tool_rounds,
                    "estimated_usage": True,
                    "billable": False,
                    "usage_accounting": "diagnostic_estimate",
                    "preflight_blocked": preflight_blocked,
                    **safe_error_metadata(
                        exc,
                        provider=self.model.provider,
                        recoverable=False,
                        failure_scope="main_model",
                    ),
                    "error_type": reason,
                },
            )
            nonlocal failure_info
            if failure_reason is None:
                error_metadata = safe_error_metadata(exc, provider=self.model.provider)
                failure_info = {
                    "reason": reason,
                    "scope": "main_model",
                    "retryable": is_transient_llm_error(exc),
                    "provider": getattr(exc, "provider", None) or self.model.provider,
                    "http_status": error_metadata.get("provider_http_status"),
                    "provider_error_code": error_metadata.get("provider_error_code"),
                }
            mark_functional_failure(reason, str(exc))
            return build_turn_result(SAFE_TECHNICAL_ERROR_ANSWER)

        async def generate_round(operation_name: str = "chat-response") -> tuple[Any, Optional[Dict[str, Any]]]:
            """One model generation plus usage accounting; returns ``(response, None)`` or ``(None, error_result)``."""
            nonlocal actual_model_used
            if dax_query_used is not None:
                report_stage(STAGE_WRITING_ANSWER)
            _debug_print(
                "llm:request:send",
                {
                    "model": self.model.physical_model,
                    "max_tokens": self.model.max_output_tokens,
                    "system": system_prompt,
                    "messages": messages,
                    "tools": tools,
                    "tool_rounds": tool_rounds,
                    "operation": operation_name,
                },
                enabled=settings_debug_enabled,
            )
            if tool_rounds > 0:
                estimated_input_tokens = await self.estimate_request_tokens_payload(
                    system_prompt=system_payload,
                    messages=cast(List[Dict[str, Any]], messages),
                    tools=tools,
                )
                if estimated_input_tokens > self.model.capabilities.context_window:
                    _debug_print(
                        "llm:request:blocked",
                        {
                            "estimated_input_tokens": estimated_input_tokens,
                            "tool_rounds": tool_rounds,
                        },
                        enabled=settings_debug_enabled,
                    )
                    return None, await build_provider_error_result(
                        reason=provider_error_type(self.model.provider, "context_too_large"),
                        exc=RuntimeError(
                            f"Prompt too long: {estimated_input_tokens} tokens > "
                            f"{self.model.capabilities.context_window} maximum"
                        ),
                        operation_name=operation_name,
                        preflight_blocked=True,
                    )
            try:
                started = time.monotonic()
                try:
                    request = replace(self._request(system_payload, messages, tools), operation=operation_name)
                    response = await self.runtime.generate(request)
                finally:
                    self.metrics["main_model"] = self.metrics.get("main_model", 0) + round((time.monotonic() - started) * 1000)
            except Exception as exc:
                if _is_prompt_too_long_error(exc):
                    _debug_print(
                        "llm:response:error",
                        {
                            **safe_error_metadata(exc, provider=self.model.provider),
                            "tool_rounds": tool_rounds,
                        },
                        enabled=settings_debug_enabled,
                    )
                    return None, await build_provider_error_result(
                        reason=provider_error_type(self.model.provider, "context_too_large"),
                        exc=exc,
                        operation_name=operation_name,
                    )
                return None, await build_provider_error_result(
                    reason=provider_error_type(
                        self.model.provider,
                        getattr(exc, "kind", None) or "provider_error",
                    ),
                    exc=exc,
                    operation_name=operation_name,
                )

            usage_metrics = response.usage.ledger_fields()
            actual_model_used = response.model or self.model.physical_model
            _add_usage_totals(
                usage_totals,
                input_tokens=usage_metrics["input_tokens"],
                output_tokens=usage_metrics["output_tokens"],
            )
            _append_ai_usage_event(
                ai_usage_events,
                provider=self.model.provider,
                model=self.model.physical_model,
                event_type="generation",
                source_type=source,
                trigger_type="user_request",
                operation_name=operation_name,
                status="success",
                input_tokens=usage_metrics["input_tokens"],
                output_tokens=usage_metrics["output_tokens"],
                total_tokens=usage_metrics["input_tokens"] + usage_metrics["output_tokens"],
                cache_write_tokens=usage_metrics["cache_write_tokens"],
                cache_read_tokens=usage_metrics["cache_read_tokens"],
                metadata_json={"tool_round": tool_rounds, "component": "main_agent", "normalized_usage": response.usage.metadata(), **self.model.metadata(), "actual_model": response.model, "actual_service_tier": response.actual_service_tier, "pricing_quote": response.pricing_quote, **response.thinking_decision},
            )
            return response, None

        async def finalize_with_retrieved_data(
            pending_calls: List[Any],
            answered: List[ToolResult],
            *,
            failure_reason: str,
            failure_message: str,
            partial_reason: str,
            partial_message: str,
            skipped_message: str,
            final_instruction: str,
        ) -> Dict[str, Any]:
            """Close the tool loop with one last tool-free answer built only from this turn's successful DAX.

            Without any successful DAX there is nothing to answer with: the turn fails with ``failure_reason``.
            """
            if dax_query_used is None:
                mark_functional_failure(failure_reason, failure_message)
                return build_turn_result(SAFE_TECHNICAL_ERROR_ANSWER)

            # Providers require a result for every tool call of the assistant message.
            answered_ids = {result.call_id for result in answered}
            closing_results = list(answered) + [
                ToolResult(call.id, skipped_message)
                for call in pending_calls
                if call.id not in answered_ids
            ]
            turn_history.append(LLMMessage("tool", tool_results=closing_results))
            turn_history.append(LLMMessage("user", final_instruction))
            report_stage(STAGE_WRITING_ANSWER)
            # Tools stay defined: Anthropic rejects a history with tool_use blocks and no tools.
            response, error_result = await generate_round("chat-response-final")
            if error_result is not None:
                return error_result
            turn_history.append(response.message())
            answer = response.text.strip()
            if response.tool_calls or not answer:
                mark_functional_failure(failure_reason, failure_message)
                return build_turn_result(SAFE_TECHNICAL_ERROR_ANSWER)
            record_recoverable_error(partial_reason, partial_message)
            _debug_print(
                f"llm:final:{partial_reason}",
                {"answer": answer, "tool_rounds": tool_rounds, "dax_rounds": dax_rounds},
                enabled=settings_debug_enabled,
            )
            return build_turn_result(answer)

        async def finalize_on_budget_exhausted(pending_calls: List[Any], answered: List[ToolResult]) -> Dict[str, Any]:
            return await finalize_with_retrieved_data(
                pending_calls, answered,
                failure_reason="tool_round_limit",
                failure_message="Maximum tool round limit reached",
                partial_reason=PARTIAL_ANSWER_TOOL_ROUND_LIMIT,
                partial_message="Tool budget exhausted; answered with the DAX data already retrieved",
                skipped_message=TOOL_CALL_SKIPPED_BUDGET_MESSAGE,
                final_instruction=BUDGET_EXHAUSTED_FINAL_INSTRUCTION,
            )

        async def finalize_on_dax_error_limit(
            pending_calls: List[Any], answered: List[ToolResult], failure_reason: str, failure_message: str,
        ) -> Dict[str, Any]:
            return await finalize_with_retrieved_data(
                pending_calls, answered,
                failure_reason=failure_reason,
                failure_message=failure_message,
                partial_reason=PARTIAL_ANSWER_DAX_ERROR_LIMIT,
                partial_message="Consecutive DAX error limit reached; answered with the DAX data already retrieved",
                skipped_message=TOOL_CALL_SKIPPED_DAX_ERRORS_MESSAGE,
                final_instruction=DAX_ERROR_LIMIT_FINAL_INSTRUCTION,
            )

        async def run_schema_tool(call_id: str, question: str) -> str:
            nonlocal schema_rounds, schema_failures, consecutive_schema_failures
            if schema_failures >= max_schema_failures:
                return SCHEMA_FAILURE_LIMIT_MESSAGE
            if schema_rounds >= max_schema_rounds:
                return SCHEMA_ROUND_LIMIT_MESSAGE
            report_stage(STAGE_READING_SCHEMA)

            _debug_print(
                "tool:get_schema_context:tool_request",
                {
                    "tool_call_id": call_id,
                    "dataset_id": dataset_id,
                    "question": question,
                    "tool_round": tool_rounds,
                    "schema_rounds": schema_rounds,
                    "schema_failures": schema_failures,
                },
                enabled=settings_debug_enabled,
            )
            try:
                tool_output = await self.tool_registry.execute_tool(
                    "get_schema_context",
                    {"question": question},
                    context,
                )
            except Exception:
                tool_output = "Error obteniendo el esquema del modelo semantico."
            if _schema_output_is_unavailable(tool_output):
                # Transient: recoverable, never consumes the schema or DAX budgets.
                schema_failures += 1
                consecutive_schema_failures += 1
                record_recoverable_error(
                    "schema_context_unavailable",
                    "Semantic model context retrieval failed transiently",
                )
                tool_output = _schema_unavailable_guidance(tool_output, consecutive_schema_failures)
            else:
                schema_rounds += 1
                consecutive_schema_failures = 0
                if _tool_output_is_error(tool_output):
                    mark_functional_failure(
                        "semantic_model_unavailable",
                        "Semantic model context could not be retrieved",
                    )
            _debug_print(
                "tool:get_schema_context:tool_response",
                {
                    "tool_call_id": call_id,
                    "tool_output": tool_output,
                },
                enabled=settings_debug_enabled,
            )
            return tool_output

        if initial_failure_reason and initial_error_message:
            mark_functional_failure(initial_failure_reason, initial_error_message)
        if initial_schema_unavailable:
            record_recoverable_error(
                "schema_context_unavailable",
                "Semantic model context retrieval failed transiently",
            )

        while True:
            response, error_result = await generate_round()
            if error_result is not None:
                return error_result

            try:
                turn_history.append(response.message())
                tool_calls = response.tool_calls
                if not tool_calls:
                    answer = response.text.strip()
                    _debug_print(
                        "llm:final",
                        {
                            "answer": answer,
                            "conversation_id": conv_id,
                            "report_id": report_id,
                            "tool_rounds": tool_rounds,
                            "token_count": token_count,
                            "history": turn_history,
                        },
                        enabled=settings_debug_enabled,
                    )
                    return build_turn_result(answer)

                tool_results: List[ToolResult] = []
                for tool_call in tool_calls:
                    tool_name = tool_call.name
                    tool_input = tool_call.arguments or {}
                    if not isinstance(tool_input, dict):
                        tool_input = {}

                    tools_called.append({"name": tool_name, "input": tool_input})

                    if tool_name == "get_schema_context":
                        raw_question = tool_input.get("question") or user_message
                        if not str(raw_question).strip():
                            raise RuntimeError("Tool get_schema_context requires a non-empty question")

                        tool_rounds += 1
                        if tool_rounds > max_requested_tool_calls:
                            return await finalize_on_budget_exhausted(tool_calls, tool_results)

                        tool_output = await run_schema_tool(tool_call.id, str(raw_question))
                        tool_results.append(
                            ToolResult(tool_call.id, _compact_tool_result_for_model(tool_output))
                        )
                        continue

                    if tool_name != "execute_dax_query":
                        mark_functional_failure(
                            "unsupported_tool",
                            f"Unsupported tool requested by the model: {tool_name}",
                        )
                        return build_turn_result(SAFE_TECHNICAL_ERROR_ANSWER)

                    dax_query = tool_input.get("dax_query")
                    if not dax_query or not str(dax_query).strip():
                        consecutive_dax_errors += 1
                        tool_results.append(
                            ToolResult(tool_call.id, "Error interno: El dax_query llego vacio. Probablemente te quedaste sin tokens o la sintaxis JSON fallo. Por favor, se mas conciso.")
                        )
                        if consecutive_dax_errors >= max_consecutive_dax_errors:
                            if dax_query_used is not None:
                                record_recoverable_error("dax_query_empty", "DAX query was empty")
                            return await finalize_on_dax_error_limit(
                                tool_calls, tool_results, "dax_query_empty", "DAX query was empty")
                        record_recoverable_error("dax_query_empty", "DAX query was empty")
                        continue

                    tool_rounds += 1
                    dax_rounds += 1
                    if dax_rounds > max_dax_rounds or tool_rounds > max_requested_tool_calls:
                        return await finalize_on_budget_exhausted(tool_calls, tool_results)

                    last_dax_attempt = str(dax_query)

                    sql_syntax_match = detect_sql_syntax_in_dax(str(dax_query))
                    if sql_syntax_match:
                        record_recoverable_error("dax_sql_syntax_blocked", "SQL syntax was blocked in a DAX query")
                        _debug_print(
                            "tool:execute_dax_query:sql_syntax_blocked",
                            {
                                "tool_call_id": tool_call.id,
                                "dataset_id": dataset_id,
                                "dax_query": str(dax_query),
                                "matched_pattern": sql_syntax_match,
                                "tool_round": tool_rounds,
                            },
                            enabled=settings_debug_enabled,
                        )
                        tool_results.append(
                            ToolResult(tool_call.id, DAX_SQL_SYNTAX_BLOCKED_MESSAGE)
                        )
                        continue

                    _debug_print(
                        "tool:execute_dax_query:request",
                        {
                            "tool_call_id": tool_call.id,
                            "dataset_id": dataset_id,
                            "dax_query": str(dax_query),
                            "tool_round": tool_rounds,
                            "dax_rounds": dax_rounds,
                        },
                        enabled=settings_debug_enabled,
                    )
                    dax_failure_reason = None
                    report_stage(STAGE_QUERYING_DATA)
                    try:
                        tool_output = await self.tool_registry.execute_tool(
                            tool_name,
                            {"dax_query": str(dax_query)},
                            context,
                        )
                    except Exception as exc:
                        dax_failure_reason = "dax_execution_exception"
                        tool_output = f"Error tecnico ejecutando DAX: {exc}"

                    dax_error_reason: Optional[str] = None
                    if dax_failure_reason or _tool_output_is_error(tool_output):
                        consecutive_dax_errors += 1
                        dax_error_reason = dax_failure_reason or "dax_generation_failed"
                        # Below the limit, or at it with data to answer from, the error was recovered from.
                        if consecutive_dax_errors < max_consecutive_dax_errors or dax_query_used is not None:
                            record_recoverable_error(dax_error_reason, "DAX query execution failed")
                    else:
                        consecutive_dax_errors = 0
                        dax_query_used = str(dax_query)
                        # A re-run returning the same rows adds nothing: keep one copy, in its latest position.
                        if (captured := _captured_dax_result(tool_output)) is not None:
                            dax_results[:] = [item for item in dax_results if item["rows"] != captured["rows"]]
                            dax_results.append(captured)
                            del dax_results[:-MAX_CAPTURED_DAX_RESULTS]

                    _debug_print(
                        "tool:execute_dax_query:response",
                        {
                            "tool_call_id": tool_call.id,
                            "tool_output": tool_output,
                        },
                        enabled=settings_debug_enabled,
                    )
                    tool_results.append(
                        ToolResult(tool_call.id, _compact_tool_result_for_model(tool_output))
                    )
                    if dax_error_reason is not None and consecutive_dax_errors >= max_consecutive_dax_errors:
                        return await finalize_on_dax_error_limit(
                            tool_calls, tool_results, dax_error_reason, "DAX query execution failed")

                turn_history.append(LLMMessage("tool", tool_results=tool_results))
                messages = cast(Any, turn_history)
                _debug_print("llm:tool_results:appended", turn_history, enabled=settings_debug_enabled)
            except Exception as exc:
                mark_functional_failure("agent_execution_exception", str(exc))
                return build_turn_result(SAFE_TECHNICAL_ERROR_ANSWER)


async def calcular_tokens_turno(
    *,
    user_message: str,
    history: List[Dict[str, Any]],
    settings: RuntimeSettings,
    schema_text: Optional[str] = None,
    custom_instructions: Optional[List[Any]] = None,
) -> int:
    """Estimate token usage for the next turn."""
    prompt_manager = PromptManager(history_limit=settings.history_limit)
    tool_registry = ToolRegistry()
    orchestrator = AgentOrchestrator(settings, prompt_manager, tool_registry)
    return await orchestrator.estimate_tokens(
        user_message=user_message,
        history=history,
        schema_text=schema_text,
        custom_instructions=custom_instructions,
    )


async def run_chat_turn(
    *,
    user_message: str,
    dataset_id: str,
    history: List[Dict[str, Any]],
    settings: RuntimeSettings,
    schema_text: Optional[str] = None,
    conversation_id: Optional[str] = None,
    report_id: Optional[int] = None,
    empresa_id: Optional[int] = None,
    powerbi_credentials: Optional[Dict[str, Any]] = None,
    custom_instructions: Optional[List[Any]] = None,
    schema_retrieval_prompt: Optional[str] = None,
    schema_table_context_limit: Optional[int] = None,
    schema_measure_context_limit: Optional[int] = None,
    report_name: Optional[str] = None,
    source: str = "chat",
    requested_model_key: Optional[str] = None,
    role_configuration=None,
    execution_service=None,
    trace_context=None,
) -> Dict[str, Any]:
    """Legacy/transitional facade; new consumers should use AnalyticsExecutor."""
    from .klara_execution import ExecutionContext, KlaraExecutionService
    from .ai_billing import generation_cost_details
    service = execution_service or KlaraExecutionService(runtime=LiteLLMRuntime(cost_resolver=generation_cost_details))
    result = await service.execute(ExecutionContext(
        user_message=user_message, dataset_id=dataset_id, history=history, settings=settings,
        schema_text=schema_text, conversation_id=conversation_id, report_id=report_id,
        report_name=report_name, empresa_id=empresa_id, source=source,
        powerbi_credentials=powerbi_credentials, custom_instructions=custom_instructions,
        schema_retrieval_prompt=schema_retrieval_prompt,
        schema_table_context_limit=schema_table_context_limit,
        schema_measure_context_limit=schema_measure_context_limit,
        requested_model_key=requested_model_key,
        role_configuration=role_configuration or settings.role_configuration,
        trace_context=trace_context or {},
    ))
    return result.to_dict()
