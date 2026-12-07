"""PrintCheck: does an AI-designed document print acceptably? (pages in range, nothing past the page width)

It lays the document out with the SAME engine, fetcher and print policies as the production PDF
(``WeasyPrintPdfRenderer``), without writing a PDF: the review generates the real PDF later, from the stored HTML.
A design that prints badly is never presented; the run keeps presenting the standard HTML.

Only horizontal overflow is checked: vertical overflow does not exist in paged media (content flows onto the next
page). Nearly empty pages are reported (``sparse_pages``) but do not fail the check: they are a quality signal for
the golden set (stage 6), not a defect.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Mapping

from .pdf_renderer import _inline_only_url_fetcher, _weasyprint
from .weasyprint_print_styles import weasyprint_print_css

DEFAULT_MIN_PAGES = 1
DEFAULT_MAX_PAGES = 20
DEFAULT_TIMEOUT_MS = 60_000
MAX_REPORTED_OVERFLOWS = 10
SPARSE_FILL_RATIO = 0.25
_TOLERANCE_PX = 1.0

REASON_ENGINE_UNAVAILABLE = "print_engine_unavailable"
REASON_LAYOUT_FAILED = "print_layout_failed"
REASON_TIMEOUT = "print_check_timeout"
REASON_TOO_FEW_PAGES = "print_too_few_pages"
REASON_TOO_MANY_PAGES = "print_too_many_pages"
REASON_OVERFLOW = "print_overflow"


@dataclass(frozen=True)
class PrintCheckResult:
    ok: bool
    pages: int = 0
    reason: str | None = None
    overflows: tuple[str, ...] = ()
    sparse_pages: tuple[int, ...] = field(default=())

    def to_payload(self) -> dict[str, Any]:
        return {"ok": self.ok, "pages": self.pages, "reason": self.reason, "overflows": list(self.overflows),
                "sparse_pages": list(self.sparse_pages)}


def _int_setting(env: Mapping[str, Any], name: str, default: int) -> int:
    try:
        value = int(env.get(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class PrintCheck:
    def __init__(self, *, min_pages: int = DEFAULT_MIN_PAGES, max_pages: int = DEFAULT_MAX_PAGES,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS):
        if min_pages < 1 or max_pages < min_pages:
            raise ValueError("need 1 <= min_pages <= max_pages")
        self.min_pages, self.max_pages, self.timeout_ms = min_pages, max_pages, timeout_ms

    @classmethod
    def from_settings(cls, config: Mapping[str, Any] | None = None) -> "PrintCheck":
        """``REPORT_DESIGN_MIN_PAGES`` / ``REPORT_DESIGN_MAX_PAGES`` / ``REPORT_PDF_TIMEOUT_MS`` (config, then env)."""
        env = {**os.environ, **{k: v for k, v in (config or {}).items() if v not in (None, "")}}
        min_pages = _int_setting(env, "REPORT_DESIGN_MIN_PAGES", DEFAULT_MIN_PAGES)
        max_pages = max(min_pages, _int_setting(env, "REPORT_DESIGN_MAX_PAGES", DEFAULT_MAX_PAGES))
        return cls(min_pages=min_pages, max_pages=max_pages,
                   timeout_ms=_int_setting(env, "REPORT_PDF_TIMEOUT_MS", DEFAULT_TIMEOUT_MS))

    async def check(self, html: str) -> PrintCheckResult:
        try:
            weasyprint = _weasyprint()
        except (ImportError, OSError):
            return PrintCheckResult(False, reason=REASON_ENGINE_UNAVAILABLE)
        try:
            pages = await asyncio.wait_for(asyncio.to_thread(self._lay_out, weasyprint, html),
                                           timeout=self.timeout_ms / 1000)
        except asyncio.TimeoutError:
            return PrintCheckResult(False, reason=REASON_TIMEOUT)
        except Exception:  # noqa: BLE001 - an engine error on this document is a failed check, never a crash
            return PrintCheckResult(False, reason=REASON_LAYOUT_FAILED)
        return self._judge(pages)

    def _judge(self, pages: list[tuple[list[str], float]]) -> PrintCheckResult:
        count = len(pages)
        overflows = tuple(f"página {number}: {item}" for number, (items, _) in enumerate(pages, start=1)
                          for item in items)[:MAX_REPORTED_OVERFLOWS]
        # The last page may be short by nature.
        sparse = tuple(number for number, (_, fill) in enumerate(pages[:-1], start=1) if fill < SPARSE_FILL_RATIO)
        reason = None
        if count < self.min_pages:
            reason = REASON_TOO_FEW_PAGES
        elif count > self.max_pages:
            reason = REASON_TOO_MANY_PAGES
        elif overflows:
            reason = REASON_OVERFLOW
        return PrintCheckResult(reason is None, count, reason, overflows, sparse)

    @staticmethod
    def _lay_out(weasyprint: Any, html: str) -> list[tuple[list[str], float]]:
        document = weasyprint.HTML(string=html, url_fetcher=_inline_only_url_fetcher(weasyprint)).render(
            stylesheets=[weasyprint.CSS(string=weasyprint_print_css())])
        return [_page_geometry(page) for page in document.pages]


def _page_geometry(page) -> tuple[list[str], float]:
    """(boxes past the printable width, how far down text reaches as a fraction of the page)."""
    box = page._page_box
    left, top = box.content_box_x(), box.content_box_y()
    right, bottom = left + box.width, top + box.height
    filled_to, overflows = top, []
    for node in box.descendants():
        if type(node).__name__ in ("PageBox", "MarginBox"):
            continue
        x, y = getattr(node, "position_x", None), getattr(node, "position_y", None)
        if x is None or y is None or not hasattr(node, "border_width"):
            continue
        end = x + node.border_width()
        if x < left - _TOLERANCE_PX or end > right + _TOLERANCE_PX:
            element = getattr(node, "element", None)
            classes = (element.get("class") or "") if element is not None else ""
            label = getattr(node, "element_tag", None) or type(node).__name__
            overflows.append(f"{label}{'.' + classes.replace(' ', '.') if classes else ''} x={x:.0f}..{end:.0f}")
        if getattr(node, "text", None):
            filled_to = max(filled_to, min(y + node.border_height(), bottom))
    return overflows, (filled_to - top) / (bottom - top) if bottom > top else 1.0
