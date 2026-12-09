"""Single home of the version identifiers used by reporting artifacts.

Nothing here imports a model, a renderer or SQLAlchemy: it is the vocabulary the
registries, the artifact store and the persisted rows share. Add a constant when a
new schema/renderer/artifact kind is introduced; never repeat the literals elsewhere.

``CURRENT_*`` is what NEW runs produce. A persisted artifact always carries its own
version, and it is resolved through the registries, never through ``CURRENT_*``.
"""
from __future__ import annotations

# FinalReport schema versions (``FinalReport.schema_version``).
FINAL_REPORT_SCHEMA_1_1 = "1.1"
FINAL_REPORT_SCHEMA_1_2 = "1.2"
FINAL_REPORT_SCHEMA_1_3 = "1.3"
FINAL_REPORT_SCHEMA_1_3_1 = "1.3.1"
FINAL_REPORT_SCHEMA_1_3_2 = "1.3.2"

# HTML renderer identities (``report_run_artifacts.renderer_version``).
HTML_RENDERER_V1 = "html-v1"
HTML_RENDERER_V2 = "html-v2"
HTML_RENDERER_V3 = "html-v3"
HTML_RENDERER_V4 = "html-v4"
HTML_RENDERER_V5 = "html-v5"
# AI presentation (``designer.py``): never registered in ``HtmlRendererRegistry``, never run on read.
HTML_RENDERER_AI_V1 = "ai-html-v1"

# New persisted runs (ReportRun) produce 1.3.2 (1.3.1 + columns / line / waterfall charts) / html-v5 ("Pulso"; presents
# 1.3.1 and 1.3.2, and is the only renderer of 1.3.2). The writer's deterministic fallback stays 1.3.1. html-v4 keeps presenting every
# stored html-v4 artifact; html-v3 stays the original renderer of 1.3.1, the default of 1.3, and keeps presenting every
# stored html-v3 artifact. 1.1 / html-v1 and 1.2 / html-v2 stay readable and renderable forever. The legacy synchronous ``/generate`` path keeps 1.1 / html-v1 on purpose (debug/comparison
# path); it does not read these constants.
CURRENT_FINAL_REPORT_SCHEMA = FINAL_REPORT_SCHEMA_1_3_2
CURRENT_HTML_RENDERER = HTML_RENDERER_V5

# ``report_run_artifacts.artifact_type``. Only the first two are persisted today;
# the rest are reserved names so later stages do not invent their own spellings.
ARTIFACT_FINAL_REPORT = "final_report"
ARTIFACT_HTML = "html"
ARTIFACT_PDF = "pdf"
ARTIFACT_MARKDOWN = "markdown"
ARTIFACT_REPORT_DRAFT = "report_draft"
# The validated ``layout-v1`` fragment an ``ai-html-v1`` HTML was expanded from (re-expandable, deterministic).
ARTIFACT_PRESENTATION_LAYOUT = "presentation_layout"

CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_HTML = "text/html; charset=utf-8"
CONTENT_TYPE_PDF = "application/pdf"
