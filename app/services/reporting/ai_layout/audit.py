"""Final audit of an expanded body: an independent allowlist pass over the HTML the expander produced.

The expander is safe by construction (it only writes allowlisted elements and escapes every text). This audit
re-parses its OUTPUT with a different code path and refuses anything outside the allowlist, so a bug in the
expander (or in a server piece it reuses) cannot ship markup the document should never contain. Classes are
checked against the design system manifest, which a generic HTML sanitizer could not do. A failure here is a
bug, never a model error: the caller falls back to the deterministic renderer.

The base allowlist is extended only by the ``MarkupPolicy`` of the design system's server pieces (extra elements,
free-text attributes, exact inline styles, inline SVG). SVG is checked here against its own strict allowlist:
drawing elements only, and every attribute value matched by a pattern (numbers, hex colours, fixed keywords), so
nothing in an SVG can load, link or run anything.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

from ..design_systems import DesignSystem
from .pieces import MarkupPolicy, server_pieces

ALLOWED_TAGS = frozenset({
    "section", "div", "header", "aside", "figure", "figcaption", "h1", "h2", "h3", "p", "span", "ul", "ol", "li",
    "strong", "blockquote", "table", "caption", "thead", "tbody", "tr", "th", "td", "br",
})
_FIXED_VALUES = {"role": {"note"}, "aria-hidden": {"true"}, "scope": {"col"}}

# -- inline SVG (only when the server pieces declare ``svg``) ------------------------------------------------
SVG_TAGS = frozenset({"svg", "g", "rect", "line", "polyline", "polygon", "circle", "text", "tspan", "title"})
_NUM = r"-?\d{1,5}(?:\.\d{1,3})?"
_SVG_NUMBER_ATTRS = ("x", "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "rx", "ry", "width", "height", "dx", "dy",
                     "font-size", "stroke-width", "opacity", "fill-opacity", "stroke-opacity")
_SVG_VALUES: dict[str, re.Pattern] = {
    **{name: re.compile(_NUM) for name in _SVG_NUMBER_ATTRS},
    "xmlns": re.compile(re.escape("http://www.w3.org/2000/svg")),
    "viewbox": re.compile(rf"{_NUM}(?: {_NUM}){{3}}"),   # HTMLParser lower-cases attribute names
    "points": re.compile(rf"{_NUM},{_NUM}(?: {_NUM},{_NUM})*"),
    "fill": re.compile(r"#[0-9a-fA-F]{3,8}|none"),
    "stroke": re.compile(r"#[0-9a-fA-F]{3,8}|none"),
    "stroke-dasharray": re.compile(rf"{_NUM}(?:[ ,]{_NUM})*"),
    "stroke-linecap": re.compile(r"butt|round|square"),
    "stroke-linejoin": re.compile(r"miter|round|bevel"),
    "text-anchor": re.compile(r"start|middle|end"),
    "font-weight": re.compile(r"[1-9]00|normal|bold"),
    "font-family": re.compile(r"[A-Za-z0-9 ,-]{1,200}"),
    "role": re.compile(r"img"),
}
_SVG_FREE_TEXT = frozenset({"aria-label"})  # escaped text, like any text node


class LayoutAuditError(RuntimeError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:5]))
        self.problems = problems


class _Auditor(HTMLParser):
    def __init__(self, classes: frozenset[str], markup: MarkupPolicy):
        super().__init__(convert_charrefs=True)
        self.classes = classes
        self.markup = markup
        self.tags = ALLOWED_TAGS | markup.tags
        self.svg_depth = 0
        self.problems: list[str] = []

    def _problem(self, message: str) -> None:
        if len(self.problems) < 20:
            self.problems.append(message)

    def _check_classes(self, tag: str, classes: list[str]) -> None:
        if unknown := [c for c in classes if c not in self.classes]:
            self._problem(f"<{tag}> classes {unknown}")

    def _start(self, tag, attrs, *, closes: bool) -> None:
        names = [name for name, _ in attrs]
        if len(set(names)) != len(names):
            self._problem(f"<{tag}> repeats an attribute")
        values = {name: value or "" for name, value in attrs}
        if tag == "svg" or self.svg_depth:
            self._svg_element(tag, values)
            if tag == "svg" and not closes:
                self.svg_depth += 1
            return
        if tag not in self.tags:
            self._problem(f"element <{tag}>")
            return
        classes = values.get("class", "").split()
        for name, value in values.items():
            if name == "class":
                self._check_classes(tag, classes)
            elif name in _FIXED_VALUES:
                if value not in _FIXED_VALUES[name]:
                    self._problem(f"<{tag}> {name}={value!r}")
            elif name == "style":
                if not self.markup.style_allowed(tag, classes, value):
                    self._problem(f"<{tag}> style={value!r}")
            elif tag in self.markup.attributes.get(name, ()):
                continue  # free text, escaped by the expander like any text
            else:
                self._problem(f"<{tag}> attribute {name!r}")

    def _svg_element(self, tag: str, values: dict[str, str]) -> None:
        if not self.markup.svg:
            self._problem(f"element <{tag}>")
            return
        if tag not in SVG_TAGS or (tag == "svg") == bool(self.svg_depth):  # <svg> only outside, the rest inside
            self._problem(f"svg element <{tag}>")
            return
        for name, value in values.items():
            if name == "class":
                self._check_classes(tag, value.split())
            elif name in _SVG_FREE_TEXT:
                continue
            elif name not in _SVG_VALUES or not _SVG_VALUES[name].fullmatch(value):
                self._problem(f"<{tag}> {name}={value[:40]!r}")

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, closes=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, closes=True)

    def handle_endtag(self, tag):
        if tag == "svg" and self.svg_depth:
            self.svg_depth -= 1

    def handle_comment(self, data):
        self._problem("comment")

    def handle_decl(self, decl):
        self._problem("declaration")

    def handle_pi(self, data):
        self._problem("processing instruction")

    def unknown_decl(self, data):
        self._problem("declaration")


def audit_body(body_html: str, design_system: DesignSystem, markup: MarkupPolicy | None = None) -> None:
    """Raises ``LayoutAuditError`` when the expanded body contains anything outside the allowlist.

    ``markup``: what the design system's server pieces add to the base allowlist (resolved from its manifest when
    omitted).
    """
    policy = markup if markup is not None else server_pieces(design_system).markup
    auditor = _Auditor(design_system.manifest.all_classes(), policy)
    auditor.feed(body_html)
    auditor.close()
    if auditor.svg_depth:
        auditor._problem("unclosed <svg>")
    if auditor.problems:
        raise LayoutAuditError(auditor.problems)
