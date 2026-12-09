"""``html-v5`` ("Pulso"): the dashboard-style presentation of ``FinalReport`` 1.3.1 and 1.3.2 (its only renderer).

Same contract and the same guarantees as ``html-v3`` / ``html-v4``: one ``FinalReportV131`` plus an explicit
``ReportTheme`` in, one standalone HTML document out; deterministic, DB-free, script-free, CSP-compatible, every
model-authored string escaped, evidence refs and ``source_section_keys`` never printed. What changes is the look:

* a COVER: the report title, the hero (headline, deck, highlighted figure), the metric strip as tiles with a coloured
  trend chip and the highlights as numbered takeaways, on a dark full page in print. The cover gathers the LEADING
  hero / metric_strip items (both are singletons) into fixed slots; every other item keeps the JSON order;
* sections open with a numbered pill; ``feature`` / ``split`` sit side by side on screen and stack in print (WeasyPrint
  does not fragment grids across pages); the rail is a quiet tinted panel;
* bar charts are table rows with a drawn bar (``bars`` / ``ranking``) or one stacked share bar with a legend
  (``distribution``); the 1.3.2 variants (``columns``, ``line``, ``waterfall``) are inline SVG drawn by
  ``svg_charts`` with the theme's colours, on a narrower canvas in a second column, and scroll sideways on a phone
  instead of shrinking their text; tables get a header band and right-aligned figure columns;
* print: running header (report title via ``string-set``, never interpolated into CSS) and "n / N" page numbers;
* large figures are compacted where they are read at a glance (tiles, highlighted figures, chart labels:
  ``203.010.481`` -> ``203,0 M``, see ``figure_display``); tables and prose keep the exact figures, and a compacted
  tile keeps the exact one in its ``title``.

Its classes live in the ``pz-`` namespace on purpose: the WeasyPrint print policies (``weasyprint_print_styles``) target
the html-v3 class names with ``!important`` and must not reshape this document. Nothing here decides anything from
the meaning of the text; the one text check is typographic (a table column whose cells are figures is right-aligned).

``html-v3`` and ``html-v4`` are persisted identities and are NOT touched.
"""
from __future__ import annotations

from . import svg_charts
from .figure_display import compact_figure, compact_series, repeated_highlight
from .svg_charts import ChartPalette, Point
from .html_renderer_v3 import _e, _paragraphs, _width
from .report_fonts import REPORT_CSP, font_faces_css
from .table_print import print_column_groups
from .report_theme import AKLARA_PULSO, ReportTheme, get_theme
from .versions import FINAL_REPORT_SCHEMA_1_3_1, FINAL_REPORT_SCHEMA_1_3_2, HTML_RENDERER_V5

_TREND = {"up": ("▲", "en alza"), "down": ("▼", "en baja"), "stable": ("▬", "estable"), "neutral": ("●", "sin tendencia")}
_IMPACT = {"positive": "pz-good", "negative": "pz-bad", "neutral": "pz-flat"}
_SEVERITY = {"high": ("pz-attn--high", "Prioridad alta"), "medium": ("pz-attn--medium", "Prioridad media"),
             "low": ("pz-attn--low", "Prioridad baja")}
_CALLOUT = {"info": ("pz-alert--info", "ℹ"), "warning": ("pz-alert--warning", "⚠"),
            "critical": ("pz-alert--critical", "⚠")}
_NOTE_TITLES = {"methodology": "Metodología", "data_quality": "Calidad de datos", "general": "Nota"}
_LAYOUT = {"standard": "pz-sec--standard", "feature": "pz-sec--feature", "split": "pz-sec--split"}
_COVER_ITEMS = ("hero", "metric_strip")
# Chart variants drawn as inline SVG (``svg_charts``; FinalReport 1.3.2). The others are HTML rows.
_DRAWN = ("columns", "line", "waterfall")
# Series colours of a distribution (stacked share bar). Violets first, then contrasting hues; cycled past eight.
_SERIES = ("#6d5ce8", "#a78bfa", "#4338ca", "#c4b5fd", "#0f766e", "#5eead4", "#9ca3af", "#d1d5db")
_FIGURE_CHARS = frozenset("0123456789.,%+-−–$€ ")
_FIGURE_UNITS = ("u$s", "usd", "ars", "mep", "mil", "pp", "días", "dias")


def _tiles_columns(count: int) -> int:
    """Columns of a tile grid: never more than three figures side by side (13-glyph amounts must fit one line)."""
    return 2 if count in (2, 4) else min(max(count, 1), 3)


def _tile_rows(count: int) -> list[int]:
    """Tiles per row of a full-width grid: never more than three, and no row with a hole (5 → 3+2, 7 → 3+2+2)."""
    if count <= 3:
        return [count] if count else []
    if count == 4:
        return [2, 2]
    rows = [3] * (count // 3)
    if count % 3 == 2:
        rows.append(2)
    elif count % 3 == 1:
        rows[-1:] = [2, 2]
    return rows



def _is_figure(cell: str) -> bool:
    """A table cell that is a figure (``$ 1.234,5``, ``+19,6%``, ``0,00 pp``, ``523``). Typography only."""
    text = cell.strip().lower()
    if not any(ch.isdigit() for ch in text):
        return False
    for unit in _FIGURE_UNITS:
        text = text.replace(unit, " ")
    rest = "".join(ch for ch in text if ch not in _FIGURE_CHARS)
    return rest in ("", "x", "m", "k", "d")


def _exact(value: str | None) -> str:
    """``title`` attribute with the exact figure when the displayed one is compacted (screen hover)."""
    return f" title=\"{_e(value)}\"" if value and compact_figure(value) != value else ""


def _figure_columns(block) -> set[str]:
    """Keys of the columns whose cells are figures (placeholders such as ``—`` or ``No disponible`` allowed)."""
    keys = set()
    for column in block.columns:
        cells = [str(row.get(column.key, "")).strip() for row in block.rows]
        figures = [cell for cell in cells if _is_figure(cell)]
        others = [cell for cell in cells if cell and not _is_figure(cell)]
        if figures and all(not any(ch.isdigit() for ch in cell) and len(cell) <= 20 for cell in others):
            keys.add(column.key)
    return keys


_CSS = """
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;color:var(--ink);font-family:var(--font-body);font-size:var(--base-font-px);line-height:1.55;-webkit-print-color-adjust:exact;print-color-adjust:exact}
h1,h2,h3,p,ul,ol,figure,blockquote{margin:0}
p+p{margin-top:.6em}
.pz-doc{margin:0 auto}
.pz-cover{background:var(--hero-background);color:var(--hero-ink)}
.pz-brand{font-size:.72em;font-weight:800;letter-spacing:.22em;text-transform:uppercase;opacity:.7}
.pz-title{font-size:1.05em;font-weight:700;margin-top:.5em;opacity:.92;string-set:pz-title content()}
.pz-cover--plain .pz-title{font-size:2.3em;line-height:1.12;font-weight:800;opacity:1;letter-spacing:-.01em}
.pz-subtitle{font-size:.9em;opacity:.75;margin-top:.25em}
.pz-chips{list-style:none;padding:0;margin:.9em 0 0}
.pz-chips li{display:inline-block;border:1px solid rgba(255,255,255,.3);border-radius:999px;padding:.12em .85em;margin:0 .4em .4em 0;font-size:.76em}
.pz-lead{margin-top:1.6em}
.pz-lead-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.75em;align-items:center;margin-top:.2em}
.pz-lead-deck{grid-column:span 2;padding-right:1.2em}
.pz-headline{font-size:var(--hero-font-px);line-height:1.1;font-weight:800;letter-spacing:-.015em}
.pz-deck{margin-top:.8em;font-size:1.05em;opacity:.85;max-width:62ch}
.pz-stat{border:1px solid rgba(255,255,255,.22);background:rgba(255,255,255,.1);border-radius:var(--radius-px);padding:.8em .95em;min-width:0}
.pz-stat-label{font-size:.7em;font-weight:700;text-transform:uppercase;letter-spacing:.09em;opacity:.68}
.pz-stat-value{font-size:2em;line-height:1.1;font-weight:800;margin-top:.15em;font-variant-numeric:tabular-nums}
.pz-stat-text{margin-top:.2em;font-size:.78em;opacity:.75}
.pz-tiles{display:grid;gap:.75em}
.pz-cols-1{grid-template-columns:minmax(0,1fr)}
.pz-cols-2{grid-template-columns:repeat(2,minmax(0,1fr))}
.pz-cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}
.pz-tiles-row{display:grid;gap:.75em}
.pz-cover .pz-tiles{margin-top:1.8em}
.pz-tile{border-radius:var(--radius-px);padding:.8em .95em;min-width:0;background:var(--surface-alt);border:1px solid var(--border)}
.pz-cover .pz-tile{background:rgba(255,255,255,.07);border-color:rgba(255,255,255,.15)}
.pz-tile-label{font-size:.7em;font-weight:700;text-transform:uppercase;letter-spacing:.09em;color:var(--muted)}
.pz-cover .pz-tile-label{color:var(--hero-ink);opacity:.68}
.pz-tile-value{font-size:1.7em;line-height:1.15;font-weight:800;margin-top:.15em;font-variant-numeric:tabular-nums}
.pz-tile-sub,.pz-tile-text{font-size:.78em;color:var(--muted);margin-top:.1em}
.pz-cover .pz-tile-sub,.pz-cover .pz-tile-text{color:var(--hero-ink);opacity:.75}
.pz-chip{display:inline-block;margin-top:.5em;border-radius:999px;padding:.08em .7em;font-size:.72em;font-weight:700}
.pz-good{background:var(--success-soft);color:var(--success)}
.pz-bad{background:var(--danger-soft);color:var(--danger)}
.pz-flat{background:var(--surface-alt);color:var(--muted);border:1px solid var(--border)}
.pz-takeaways{margin:1.8em 0 0;padding:0;list-style:none;counter-reset:pz-take}
.pz-takeaways li{position:relative;padding-left:2.1em;margin-bottom:.55em;font-size:.92em;counter-increment:pz-take}
.pz-takeaways li::before{content:counter(pz-take);position:absolute;left:0;top:.05em;width:1.45em;height:1.45em;line-height:1.45em;text-align:center;border-radius:50%;background:var(--primary);color:#fff;font-size:.8em;font-weight:800}
.pz-sec{margin-top:2.4em}
.pz-sec-head{margin-bottom:.55em}
.pz-kick{display:inline-block;background:var(--primary);color:#fff;font-weight:800;font-size:.76em;border-radius:6px;padding:.1em .6em;letter-spacing:.06em;font-variant-numeric:tabular-nums}
.pz-kick--alert{background:var(--danger)}
.pz-sec h2{font-size:1.65em;line-height:1.2;font-weight:800;letter-spacing:-.01em;margin-top:.3em}
.pz-lede{font-size:1.02em;color:var(--ink);margin-bottom:1em;max-width:80ch}
.pz-lede p{opacity:.88}
.pz-body{display:grid;gap:1.4em;align-items:start}
.pz-sec--feature .pz-body{grid-template-columns:minmax(0,1.35fr) minmax(0,.9fr)}
.pz-sec--split .pz-body{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
.pz-main>*+*,.pz-rail>*+*{margin-top:1em}
.pz-rail{background:var(--primary-soft);border-radius:var(--radius-px);padding:1em 1.1em}
.pz-rail .pz-tiles{grid-template-columns:minmax(0,1fr)}
.pz-rail .pz-tile{background:var(--surface)}
.pz-unavailable{border:1px dashed var(--border);background:var(--surface-alt);border-radius:var(--radius-px);padding:.9em 1.1em;color:var(--muted)}
.pz-list{padding-left:1.3em}
.pz-list li{margin-bottom:.35em}
.pz-list li::marker{color:var(--primary)}
.pz-card{border:1px solid var(--border);border-radius:var(--radius-px);background:var(--surface-alt);padding:.85em 1em}
.pz-card-title{font-size:.72em;font-weight:800;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:.6em}
.pz-bars{width:100%;border-collapse:collapse;table-layout:fixed;font-size:.88em}
.pz-bars td,.pz-bars th{padding:.28em .4em;border:0;vertical-align:middle;text-align:left}
.pz-bars th{font-size:.82em;font-weight:700;color:var(--muted)}
.pz-col-rank{width:2.4em}.pz-col-label{width:34%}.pz-col-value{width:18%}.pz-col-second{width:15%}
.pz-rank{white-space:nowrap;font-weight:800;color:var(--primary);font-variant-numeric:tabular-nums}
.pz-bar-label{overflow-wrap:anywhere}
.pz-track{display:block;height:.75em;background:var(--primary-soft);border-radius:999px;overflow:hidden}
.pz-fill{display:block;height:100%;background:var(--primary);border-radius:999px}
.pz-fill--neg{background:var(--danger)}
.pz-num{font-variant-numeric:tabular-nums;white-space:nowrap}
.pz-bars .pz-num,.pz-table .pz-num{text-align:right}
.pz-bars th.pz-num{white-space:normal}
.pz-bars .pz-num{font-weight:700}
.pz-bars .pz-second{font-weight:400;color:var(--muted)}
.pz-stack{display:flex;height:1.1em;border-radius:999px;overflow:hidden;background:var(--primary-soft);margin-bottom:.7em}
.pz-seg{display:block;height:100%;border-right:2px solid var(--surface-alt)}
.pz-seg:last-child{border-right:0}
.pz-swatch{display:inline-block;width:.75em;height:.75em;border-radius:3px;margin-right:.5em;vertical-align:-.05em}
.pz-svg{display:block;width:100%;height:auto}
.pz-chart--narrow .pz-svg{max-width:440px;margin:0 auto}
.pz-legend{font-size:.78em;color:var(--muted);margin-top:.5em}
.pz-legend>span{margin-right:1.1em;white-space:nowrap}
.pz-table{width:100%;border-collapse:collapse;font-size:.86em}
.pz-table caption{caption-side:top;text-align:left;font-size:.84em;font-weight:800;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);padding-bottom:.5em}
.pz-table th{background:var(--primary-soft);color:var(--primary);font-size:.86em;font-weight:800;text-align:left;padding:.45em .6em;border-bottom:2px solid var(--primary)}
.pz-table td{padding:.4em .6em;border-bottom:1px solid var(--border);vertical-align:top}
.pz-table tbody tr:nth-child(even) td{background:var(--surface-alt)}
.pz-table td:first-child{font-weight:600}
.pz-table-wrap{overflow-x:auto}
.pz-table-print{display:none}
.pz-alert{border-radius:var(--radius-px);padding:.75em 1em;border:1px solid;border-left-width:5px}
.pz-alert-title{font-weight:800;margin-bottom:.15em}
.pz-alert--info{background:var(--info-soft);border-color:var(--info)}.pz-alert--info .pz-alert-title{color:var(--info)}
.pz-alert--warning{background:var(--warning-soft);border-color:var(--warning)}.pz-alert--warning .pz-alert-title{color:var(--warning)}
.pz-alert--critical{background:var(--danger-soft);border-color:var(--danger)}.pz-alert--critical .pz-alert-title{color:var(--danger)}
.pz-quote{border-left:5px solid var(--primary);background:var(--primary-soft);border-radius:0 var(--radius-px) var(--radius-px) 0;padding:.9em 1.1em}
.pz-quote p{font-size:1.12em;font-weight:600;line-height:1.4}
.pz-quote-value{display:inline-block;font-size:1.9em;font-weight:800;color:var(--primary);margin:.25em .4em 0 0;font-variant-numeric:tabular-nums}
.pz-quote-label{font-size:.85em;color:var(--muted)}
.pz-annot{font-size:.8em;color:var(--muted);border-left:3px solid var(--accent);padding:.05em 0 .05em .7em}
.pz-attn-list>*+*{margin-top:.6em}
.pz-attn{border-radius:var(--radius-px);padding:.7em 1em;border-left:5px solid}
.pz-attn h3{font-size:1em;font-weight:800;margin:.15em 0 .2em}
.pz-badge{font-size:.68em;font-weight:800;text-transform:uppercase;letter-spacing:.08em}
.pz-attn--high{background:var(--danger-soft);border-color:var(--danger)}.pz-attn--high .pz-badge{color:var(--danger)}
.pz-attn--medium{background:var(--warning-soft);border-color:var(--warning)}.pz-attn--medium .pz-badge{color:var(--warning)}
.pz-attn--low{background:var(--info-soft);border-color:var(--info)}.pz-attn--low .pz-badge{color:var(--info)}
.pz-notes{font-size:.86em;color:var(--muted)}
.pz-notes h2{font-size:1.15em;color:var(--ink);margin-top:0}
.pz-notes ul{padding-left:1.3em;margin-top:.5em}
.pz-colophon{margin-top:2.6em;padding-top:.8em;border-top:1px solid var(--border);font-size:.78em;color:var(--muted)}
.pz-headline,.pz-cover--plain .pz-title,.pz-sec h2,.pz-notes h2,.pz-attn h3,.pz-stat-value,.pz-tile-value,.pz-quote-value,.pz-quote p,.pz-kick{font-family:var(--font-display);font-weight:600;letter-spacing:-.01em}
.pz-headline{font-weight:500}
@media screen{
body{background:var(--paper)}
.pz-doc{max-width:var(--content-max-px);margin:28px auto;background:var(--surface);border-radius:calc(var(--radius-px) + 8px);overflow:hidden;box-shadow:0 1px 2px rgba(20,18,56,.06),0 12px 32px rgba(20,18,56,.08);padding-bottom:40px}
.pz-cover{padding:44px 48px 40px;background-image:linear-gradient(160deg,rgba(255,255,255,.07) 0%,rgba(255,255,255,0) 45%,rgba(0,0,0,.28) 100%)}
.pz-sec,.pz-colophon{margin-left:48px;margin-right:48px}
}
@media screen and (max-width:BREAKPOINTpx){
.pz-doc{margin:0;border-radius:0}
.pz-cover{padding:28px 20px 26px}
.pz-sec,.pz-colophon{margin-left:20px;margin-right:20px}
.pz-headline{font-size:calc(var(--hero-font-px) * .7)}
.pz-lead-row,.pz-sec--feature .pz-body,.pz-sec--split .pz-body{grid-template-columns:minmax(0,1fr)}
.pz-lead-deck{grid-column:auto;padding-right:0}
.pz-tiles--rows{grid-template-columns:repeat(2,minmax(0,1fr))}.pz-tiles-row{display:contents}
.pz-cols-3{grid-template-columns:repeat(2,minmax(0,1fr))}
.pz-col-label{width:40%}.pz-col-value{width:26%}
}
@media screen and (max-width:480px){.pz-cols-2,.pz-cols-3,.pz-tiles--rows{grid-template-columns:minmax(0,1fr)}
.pz-chart--columns,.pz-chart--line,.pz-chart--waterfall{overflow-x:auto}
.pz-chart--columns .pz-svg,.pz-chart--line .pz-svg,.pz-chart--waterfall .pz-svg{min-width:520px}
.pz-chart--narrow .pz-svg{min-width:330px}}
@page{size:A4;margin:19mm 15mm 16mm;
@top-left{content:string(pz-title);font:600 7.5pt FONT;color:MUTED;vertical-align:bottom;padding-bottom:3mm}
@top-right{content:"KLARA";font:800 7.5pt FONT;color:PRIMARY;letter-spacing:.2em;vertical-align:bottom;padding-bottom:3mm}
@bottom-right{content:counter(page) " / " counter(pages);font:600 7.5pt FONT;color:MUTED}}
@page pz-cover{margin:18mm 16mm 16mm;background:HERO;
@top-left{content:none}@top-right{content:none}@bottom-right{content:none}}
@media print{
html,body{background:transparent}
.pz-cover{page:pz-cover;break-after:page;background:none}
.pz-headline{font-size:25pt}
.pz-cover--plain .pz-title{font-size:25pt}
.pz-stat-value{font-size:18pt}
.pz-tile-value{font-size:15.5pt}
.pz-sec h2{font-size:15.5pt}
.pz-sec{margin-top:7mm}
.pz-body{display:block}
.pz-body>*+*{margin-top:1em}
.pz-sec--feature .pz-rail .pz-tiles{grid-template-columns:repeat(2,minmax(0,1fr))}
.pz-table-wrap{overflow:visible}
.pz-table-wrap--screen{display:none}
.pz-table-print{display:block}
.pz-table-print>.pz-table+.pz-table{margin-top:1em}
.pz-table thead{display:table-header-group}
.pz-tile,.pz-stat,.pz-card,.pz-alert,.pz-quote,.pz-annot,.pz-attn,.pz-unavailable,.pz-takeaways li,tr{break-inside:avoid}
.pz-tiles{break-inside:avoid}
.pz-sec-head{break-inside:avoid}
.pz-sec-head,.pz-sec h2,.pz-card-title,.pz-table caption{break-after:avoid}
.pz-colophon{break-inside:avoid}}
"""


class HtmlReportRendererV5:
    """``FinalReportV131`` (+ theme) -> standalone HTML document (string). Deterministic and DB-free.

    Its identity is persisted next to every HTML it produces: a change that alters existing output means a NEW
    renderer version, never an edit of this one in place.
    """

    renderer_version = HTML_RENDERER_V5
    supported_schema_versions = (FINAL_REPORT_SCHEMA_1_3_1, FINAL_REPORT_SCHEMA_1_3_2)

    def __init__(self, theme: ReportTheme | None = None):
        self.theme = theme if theme is not None else get_theme(AKLARA_PULSO.theme_id)

    def render(self, report, theme: ReportTheme | None = None) -> str:
        theme = theme if theme is not None else self.theme
        items = list(report.items)
        lead = []
        while items and items[0].type in _COVER_ITEMS:   # the leading hero / metric strip make the cover
            lead.append(items.pop(0))
        body = [self._cover(report, lead)]
        numbers = iter(range(1, len(items) + 1))
        palette = ChartPalette.from_theme(theme)
        for item in items:  # the JSON order is the authority for everything after the cover
            body.append(self._item(item, numbers, palette))
        body.append("<footer class=\"pz-colophon\">Informe generado automáticamente por KLARA a partir de datos "
                    "analíticos verificados.</footer>")
        css = theme.css_variables() + (
            _CSS.replace("BREAKPOINT", str(theme.breakpoint_px)).replace("FONT", theme.font_body)
            .replace("MUTED", theme.muted).replace("PRIMARY", theme.primary).replace("HERO", theme.hero_background))
        return (
            "<!DOCTYPE html>\n<html lang=\"es\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{REPORT_CSP}\">"
            f"<title>{_e(report.title)}</title><style>{font_faces_css(theme.font_body, theme.font_display)}{css}</style></head>"
            f"<body><main class=\"pz-doc\">{''.join(body)}</main></body></html>\n"
        )

    # -- cover ------------------------------------------------------------------------------
    def _cover(self, report, lead) -> str:
        hero = next((item for item in lead if item.type == "hero"), None)
        strip = next((item for item in lead if item.type == "metric_strip"), None)
        chips = list(hero.metadata) if hero is not None and hero.metadata else self._period_chips(report.period)
        parts = ["<div class=\"pz-brand\">KLARA · Informe</div>", f"<h1 class=\"pz-title\">{_e(report.title)}</h1>"]
        if report.subtitle:
            parts.append(f"<p class=\"pz-subtitle\">{_e(report.subtitle)}</p>")
        if chips:
            parts.append("<ul class=\"pz-chips\">" + "".join(f"<li>{_e(chip)}</li>" for chip in chips) + "</ul>")
        metrics = list(strip.metrics) if strip is not None else []
        if hero is not None:
            # a highlighted figure that a tile already shows is not repeated beside the headline
            parts.append(self._lead(hero, highlight=repeated_highlight(report) is None))
        if metrics:
            parts.append(self._tile_rows(metrics))
        if hero is not None and hero.highlights:
            parts.append("<ol class=\"pz-takeaways\">"
                         + "".join(f"<li>{_e(entry.text)}</li>" for entry in hero.highlights) + "</ol>")
        plain = "" if hero is not None else " pz-cover--plain"
        return f"<header class=\"pz-cover{plain}\">{''.join(parts)}</header>"

    @staticmethod
    def _period_chips(period) -> list[str]:
        chips = []
        if period.label:
            chips.append(period.label)
        if period.start or period.end:
            chips.append(f"{period.start or '…'} – {period.end or '…'}")
        if period.comparison_label:
            chips.append(f"Comparado con {period.comparison_label}")
        return chips

    @staticmethod
    def _lead(hero, *, highlight: bool = True) -> str:
        """Headline across the cover; under it the deck, with the highlighted figure beside it when there is one.

        The figure sits in the last of three columns, the same grid as the tiles below, so it lines up with them.
        """
        deck = f"<p class=\"pz-deck\">{_e(hero.deck)}</p>" if hero.deck else ""
        headline = f"<h2 class=\"pz-headline\">{_e(hero.headline)}</h2>"
        if hero.highlight is None or not highlight:
            return f"<div class=\"pz-lead\">{headline}{deck}</div>"
        stat = HtmlReportRendererV5._stat(hero.highlight)
        return (f"<div class=\"pz-lead\">{headline}<div class=\"pz-lead-row\"><div class=\"pz-lead-deck\">{deck}</div>"
                f"{stat}</div></div>")

    # -- tiles (metric strip and metric cards) ----------------------------------------------
    @staticmethod
    def _chip(card) -> str:
        if not card.trend:
            return ""
        glyph, label = _TREND[card.trend]
        return (f"<span class=\"pz-chip {_IMPACT[card.impact or 'neutral']}\"><span aria-hidden=\"true\">{glyph}</span> "
                f"{_e(label)}</span>")

    @classmethod
    def _tile(cls, card) -> str:
        """One metric tile (also a server piece of the ``aklara-pulso`` design system)."""
        sub = (f"<div class=\"pz-tile-sub\">{_e(compact_figure(card.secondary_value))}</div>"
               if card.secondary_value else "")
        text = f"<div class=\"pz-tile-text\">{_e(card.supporting_text)}</div>" if card.supporting_text else ""
        return (f"<div class=\"pz-tile\"><div class=\"pz-tile-label\">{_e(card.label)}</div>"
                f"<div class=\"pz-tile-value\"{_exact(card.value)}>{_e(compact_figure(card.value))}</div>"
                f"{sub}{text}{cls._chip(card)}</div>")

    @staticmethod
    def _stat(highlight) -> str:
        """The highlighted figure beside the headline (also a server piece of ``aklara-pulso``)."""
        support = (f"<div class=\"pz-stat-text\">{_e(highlight.supporting_text)}</div>"
                   if highlight.supporting_text else "")
        return (f"<aside class=\"pz-stat\"><div class=\"pz-stat-label\">{_e(highlight.label)}</div>"
                f"<div class=\"pz-stat-value\"{_exact(highlight.value)}>{_e(compact_figure(highlight.value))}</div>"
                f"{support}</aside>")

    def _tiles(self, cards) -> str:
        tiles = "".join(self._tile(card) for card in cards)
        return f"<div class=\"pz-tiles pz-cols-{_tiles_columns(len(cards))}\">{tiles}</div>"

    def _tile_rows(self, cards) -> str:
        """Full-width tiles (cover and a strip between sections): even rows, so no row is left with a hole."""
        cards, rows, start = list(cards), [], 0
        for size in _tile_rows(len(cards)):
            tiles = "".join(self._tile(card) for card in cards[start:start + size])
            rows.append(f"<div class=\"pz-tiles-row pz-cols-{size}\">{tiles}</div>")
            start += size
        return f"<div class=\"pz-tiles pz-tiles--rows\">{''.join(rows)}</div>"

    # -- items --------------------------------------------------------------------------------
    def _item(self, item, numbers, palette: ChartPalette) -> str:
        kind = getattr(item, "type", None)
        if kind == "section":
            return self._section(item, next(numbers), palette)
        if kind == "metric_strip":   # a strip that does not lead the report stays where the writer put it
            return f"<section class=\"pz-sec\">{self._tile_rows(item.metrics)}</section>" if item.metrics else ""
        if kind == "hero":
            return f"<section class=\"pz-sec pz-cover-late\">{self._late_hero(item)}</section>"
        if kind == "attention_grid":
            return self._attention(item)
        if kind == "notes":
            return f"<section class=\"pz-sec pz-notes\"><h2>Notas</h2>{_paragraphs(item.text)}</section>"
        if kind == "methodology_notes":
            return self._methodology(item)
        return ""  # unknown item types are never rendered

    def _late_hero(self, hero) -> str:
        """A hero that does not lead the report (unusual): a quote-like panel in place, never moved to the cover."""
        deck = f"<p>{_e(hero.deck)}</p>" if hero.deck else ""
        stat = ""
        if hero.highlight is not None:
            stat = (f"<div><span class=\"pz-quote-value\">{_e(compact_figure(hero.highlight.value))}</span>"
                    f"<span class=\"pz-quote-label\">{_e(hero.highlight.label)}</span></div>")
        bullets = "".join(f"<li>{_e(entry.text)}</li>" for entry in hero.highlights)
        bullets = f"<ul class=\"pz-list\">{bullets}</ul>" if bullets else ""
        return (f"<div class=\"pz-quote\"><p>{_e(hero.headline)}</p>{stat}</div>"
                f"<div class=\"pz-lede\">{deck}</div>{bullets}")

    def _section(self, section, number: int, palette: ChartPalette) -> str:
        layout = _LAYOUT.get(section.layout, "pz-sec--standard")
        head = (f"<div class=\"pz-sec-head\"><span class=\"pz-kick\">{number:02d}</span>"
                f"<h2>{_e(section.title)}</h2></div>")
        if section.status == "unavailable":
            return (f"<section class=\"pz-sec {layout}\" id=\"section-{number}\">{head}"
                    f"<div class=\"pz-unavailable\" role=\"note\">{_paragraphs(section.summary)}</div></section>")
        lede = f"<div class=\"pz-lede\">{_paragraphs(section.summary)}</div>"
        # A second column is narrow on screen: its drawings use a narrower canvas so their text keeps its size.
        narrow = section.layout in ("feature", "split") and bool(section.secondary_blocks)
        main = "".join(self._block(block, palette, narrow and section.layout == "split") for block in section.blocks)
        rail = "".join(self._block(block, palette, narrow) for block in section.secondary_blocks)
        if section.layout == "feature" and rail:
            content = (f"<div class=\"pz-body\"><div class=\"pz-main\">{main}</div>"
                       f"<aside class=\"pz-rail\">{rail}</aside></div>")
        elif section.layout == "split" and rail:
            content = (f"<div class=\"pz-body\"><div class=\"pz-main\">{main}</div>"
                       f"<div class=\"pz-main\">{rail}</div></div>")
        else:  # standard (or a feature/split without a second column): one column
            content = f"<div class=\"pz-main\">{main}{rail}</div>"
        return f"<section class=\"pz-sec {layout}\" id=\"section-{number}\">{head}{lede}{content}</section>"

    # -- blocks -------------------------------------------------------------------------------
    def _block(self, block, palette: ChartPalette, narrow: bool = False) -> str:
        kind = getattr(block, "type", None)
        if kind == "paragraph":
            return f"<div class=\"pz-text\">{_paragraphs(block.text)}</div>"
        if kind == "bullet_list":
            return "<ul class=\"pz-list\">" + "".join(f"<li>{_e(item)}</li>" for item in block.items) + "</ul>"
        if kind == "table":
            return self._table(block)
        if kind == "callout":
            css, glyph = _CALLOUT[block.severity]
            return (f"<div class=\"pz-alert {css}\" role=\"note\"><div class=\"pz-alert-title\">"
                    f"<span aria-hidden=\"true\">{glyph}</span> {_e(block.title)}</div>{_paragraphs(block.text)}</div>")
        if kind == "pull_quote":
            stat = ""
            if block.stat is not None:
                stat = (f"<div><span class=\"pz-quote-value\">{_e(compact_figure(block.stat.value))}</span>"
                        f"<span class=\"pz-quote-label\">{_e(block.stat.label)}</span></div>")
            return f"<blockquote class=\"pz-quote\"><p>{_e(block.text)}</p>{stat}</blockquote>"
        if kind == "annotation":
            return f"<p class=\"pz-annot\">{_e(block.text)}</p>"
        if kind == "metric_cards":
            return self._tiles(block.cards)
        if kind == "bar_chart":
            if block.variant in _DRAWN:
                return self._drawn(block, palette, narrow)
            return self._distribution(block) if block.variant == "distribution" else self._bars(block)
        return ""  # unknown block types are never rendered

    @staticmethod
    def _table(block) -> str:
        """One scrolling table on screen; a table too wide for A4 also prints as stacked column groups that repeat
        the first column (``table_print``), shown only on paper."""
        figures = _figure_columns(block)
        by_key = {column.key: column for column in block.columns}

        def table(columns, caption: str | None) -> str:
            cls = lambda column: " class=\"pz-num\"" if column.key in figures else ""
            head = "".join(f"<th scope=\"col\"{cls(column)}>{_e(column.label)}</th>" for column in columns)
            rows = "".join(
                "<tr>" + "".join(f"<td{cls(column)}>{_e(row.get(column.key, '—'))}</td>" for column in columns)
                + "</tr>" for row in block.rows)
            caption_html = f"<caption>{_e(caption)}</caption>" if caption else ""
            return f"<table class=\"pz-table\">{caption_html}<thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>"

        groups = print_column_groups([column.key for column in block.columns], block.rows,
                                     {column.key: column.label for column in block.columns}, figures)
        if len(groups) == 1:
            return f"<div class=\"pz-table-wrap\">{table(block.columns, block.caption)}</div>"
        parts = []
        for index, keys in enumerate(groups, start=1):
            caption = f"{block.caption} ({index}/{len(groups)})" if block.caption else None
            parts.append(table([by_key[key] for key in keys], caption))
        return (f"<div class=\"pz-table-wrap pz-table-wrap--screen\">{table(block.columns, block.caption)}</div>"
                f"<div class=\"pz-table-print\" aria-hidden=\"true\">{''.join(parts)}</div>")

    @staticmethod
    def _bars(chart) -> str:
        ranking = chart.variant == "ranking"
        second = chart.secondary_series_ref is not None or any(i.secondary_formatted_value for i in chart.items)
        scale = max((abs(item.value) for item in chart.items), default=0)
        cols = ("<col class=\"pz-col-rank\">" if ranking else "") + "<col class=\"pz-col-label\"><col>" \
            "<col class=\"pz-col-value\">" + ("<col class=\"pz-col-second\">" if second else "")
        head = ""
        if second and chart.secondary_label:
            head = ("<thead><tr>" + ("<th></th>" if ranking else "") + "<th></th><th></th><th></th>"
                    f"<th class=\"pz-num\">{_e(chart.secondary_label)}</th></tr></thead>")
        labels = compact_series([item.value for item in chart.items], [item.formatted_value for item in chart.items])
        rows = []
        for position, (item, label) in enumerate(zip(chart.items, labels), start=1):
            fill = "pz-fill pz-fill--neg" if item.value < 0 else "pz-fill"
            rank = f"<td class=\"pz-rank\">{position}</td>" if ranking else ""
            extra = (f"<td class=\"pz-num pz-second\">{_e(compact_figure(item.secondary_formatted_value) or '—')}</td>"
                     if second else "")
            rows.append(f"<tr>{rank}<td class=\"pz-bar-label\">{_e(item.label)}</td>"
                        f"<td><span class=\"pz-track\"><span class=\"{fill}\" style=\"width:{_width(item.value, scale)}%\">"
                        f"</span></span></td><td class=\"pz-num\">{_e(label)}</td>{extra}</tr>")
        return (f"<figure class=\"pz-card pz-chart pz-chart--{chart.variant}\">"
                f"<figcaption class=\"pz-card-title\">{_e(chart.title)}</figcaption>"
                f"<table class=\"pz-bars\"><colgroup>{cols}</colgroup>{head}<tbody>{''.join(rows)}</tbody></table></figure>")

    @staticmethod
    def _drawn(chart, palette: ChartPalette, narrow: bool) -> str:
        """``columns`` / ``line`` / ``waterfall`` (1.3.2) as inline SVG; the figures are the chart's own items."""
        labels = compact_series([item.value for item in chart.items], [item.formatted_value for item in chart.items])
        points = [Point(item.label, item.value, label, item.formatted_value) for item, label in zip(chart.items, labels)]
        width = svg_charts.RAIL_WIDTH if narrow else svg_charts.MAIN_WIDTH
        if chart.variant == "waterfall":
            drawing = svg_charts.waterfall(points, chart.totals, chart.title, palette, width)
            swatch = lambda color, text: (f"<span><span class=\"pz-swatch\" style=\"background:{color}\"></span>"
                                          f"{text}</span>")
            legend = ("<p class=\"pz-legend\">" + swatch(palette.primary, "Total") + swatch(palette.positive, "Suma")
                      + swatch(palette.negative, "Resta") + "</p>")
        else:
            drawing = getattr(svg_charts, chart.variant)(points, chart.title, palette, width)
            legend = ""
        size = " pz-chart--narrow" if narrow else ""
        return (f"<figure class=\"pz-card pz-chart pz-chart--{chart.variant}{size}\">"
                f"<figcaption class=\"pz-card-title\">{_e(chart.title)}</figcaption>{drawing}{legend}</figure>")

    @staticmethod
    def _distribution(chart) -> str:
        scale = sum(max(item.value, 0) for item in chart.items)
        segments, legend = [], []
        second = any(item.secondary_formatted_value for item in chart.items)
        labels = compact_series([item.value for item in chart.items], [item.formatted_value for item in chart.items])
        for index, (item, label) in enumerate(zip(chart.items, labels)):
            color = _SERIES[index % len(_SERIES)]
            if item.value > 0 and scale > 0:
                segments.append(f"<span class=\"pz-seg\" style=\"width:{_width(item.value, scale)}%;"
                                f"background:{color}\"></span>")
            extra = (f"<td class=\"pz-num pz-second\">{_e(compact_figure(item.secondary_formatted_value) or '—')}</td>"
                     if second else "")
            legend.append(f"<tr><td class=\"pz-bar-label\"><span class=\"pz-swatch\" style=\"background:{color}\">"
                          f"</span>{_e(item.label)}</td><td class=\"pz-num\">{_e(label)}</td>{extra}</tr>")
        cols = "<col><col class=\"pz-col-value\">" + ("<col class=\"pz-col-second\">" if second else "")
        return (f"<figure class=\"pz-card pz-chart pz-chart--distribution\">"
                f"<figcaption class=\"pz-card-title\">{_e(chart.title)}</figcaption>"
                f"<div class=\"pz-stack\" aria-hidden=\"true\">{''.join(segments)}</div>"
                f"<table class=\"pz-bars\"><colgroup>{cols}</colgroup><tbody>{''.join(legend)}</tbody></table></figure>")

    # -- closing items --------------------------------------------------------------------------
    @staticmethod
    def _attention(grid) -> str:
        head = ("<div class=\"pz-sec-head\"><span class=\"pz-kick pz-kick--alert\" aria-hidden=\"true\">!</span>"
                "<h2>Puntos de atención</h2></div>")
        if not grid.points:
            return (f"<section class=\"pz-sec pz-attention\">{head}"
                    "<p>No se identificaron puntos que requieran atención especial.</p></section>")
        cards = "".join(HtmlReportRendererV5._attention_card(point) for point in grid.points)
        return f"<section class=\"pz-sec pz-attention\">{head}<div class=\"pz-attn-list\">{cards}</div></section>"

    @staticmethod
    def _attention_card(point) -> str:
        """One attention point (also a server piece of ``aklara-pulso``)."""
        css, label = _SEVERITY[point.severity]
        return (f"<div class=\"pz-attn {css}\"><div class=\"pz-badge\">{label}</div>"
                f"<h3>{_e(point.title)}</h3>{_paragraphs(point.text)}</div>")

    @staticmethod
    def _methodology(item) -> str:
        if not item.notes:
            return ""
        entries = "".join(f"<li><strong>{_e(_NOTE_TITLES[note.kind])}:</strong> {_e(note.text)}</li>"
                          for note in item.notes)
        return f"<section class=\"pz-sec pz-notes\"><h2>Notas y metodología</h2><ul>{entries}</ul></section>"
