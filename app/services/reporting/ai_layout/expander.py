"""``LayoutExpander``: a ``ValidatedLayout`` -> the final HTML document (deterministic, pure).

Structural elements are re-emitted from the validated tree (allowlisted tag + manifest classes, nothing else);
label text is escaped; every reference is replaced by report content rendered by the design system's server pieces
(``pieces``: html-v3's or html-v5's frozen helpers for cards, blocks, charts, tables) or by the small text
renderers below. Same layout + same report => byte-identical HTML. The body then goes through ``audit_body``
before it is wrapped in the design system's document shell.
"""
from __future__ import annotations

from ..design_systems import DesignSystem
from ..html_renderer_v3 import _e, _paragraphs
from .audit import audit_body
from .catalog import CatalogEntry
from .parser import Node
from .pieces import UnknownServerPiecesError, server_pieces
from .validator import ValidatedLayout


class LayoutExpansionError(RuntimeError):
    """The layout was validated for another design system, or a ref vanished: a programming error."""


class LayoutExpander:
    def __init__(self, design_system: DesignSystem):
        self.system = design_system
        self.manifest = design_system.manifest
        try:
            self._pieces = server_pieces(design_system)
        except UnknownServerPiecesError as exc:
            raise LayoutExpansionError(str(exc)) from exc

    def expand(self, layout: ValidatedLayout, *, title: str) -> str:
        return self.system.document(self.body(layout), title=title)

    def body(self, layout: ValidatedLayout) -> str:
        """The expanded body alone (audited), e.g. for tests and previews."""
        if layout.design_system_ref != self.system.ref:
            raise LayoutExpansionError(f"layout validated for {layout.design_system_ref}, not {self.system.ref}")
        body = "".join(self._node(child, layout, False) for child in layout.root.children)
        audit_body(body, self.system, self._pieces.markup)
        return body

    # -- tree ------------------------------------------------------------------------------------------------
    def _node(self, node: Node | str, layout: ValidatedLayout, narrow: bool) -> str:
        if isinstance(node, str):  # only label text survives validation
            return _e(" ".join(node.split()))
        if node.tag.startswith("k-"):
            entry = layout.catalog.get(node.attrs.get("ref", ""))
            if entry is None:
                raise LayoutExpansionError(f"unknown ref {node.attrs.get('ref')!r} in a validated layout")
            return self._reference(node, entry, layout, narrow)
        classes = node.classes()
        narrow = narrow or any(getattr(self.manifest.component_for_class(css), "narrow", False) for css in classes)
        inner = "".join(self._node(child, layout, narrow) for child in node.children)
        return f"<{node.tag} class=\"{_e(' '.join(classes))}\">{inner}</{node.tag}>"

    def _reference(self, node: Node, entry: CatalogEntry, layout: ValidatedLayout, narrow: bool) -> str:
        tag, pieces = node.tag, self._pieces
        if tag == "k-text":
            return self._text(entry, self.manifest.text_style(node.attrs["as"]))
        if tag == "k-metric":
            return pieces.metric(entry.value, node.attrs.get("variant", "strip"))
        if tag == "k-block":
            return pieces.block(entry.value, narrow=narrow)
        if tag == "k-attention":
            if entry.value is None and not entry.covers:
                return pieces.no_attention()
            points = [layout.catalog.get(ref).value for ref in entry.covers] if entry.covers else [entry.value]
            return "".join(pieces.attention(point) for point in points)
        if tag == "k-methodology":
            return pieces.methodology(entry.value)
        raise LayoutExpansionError(f"unknown reference tag <{tag}>")

    # -- texts -----------------------------------------------------------------------------------------------
    def _text(self, entry: CatalogEntry, style) -> str:
        element, css = style.element, _e(style.class_name)
        kind = entry.kind
        if kind == "line":
            text = _e(entry.value)
            html = (f"<div class=\"{css}\"><p>{text}</p></div>" if element == "div"
                    else f"<{element} class=\"{css}\">{text}</{element}>")
        elif kind == "paragraphs":
            html = f"<div class=\"{css}\">{_paragraphs(entry.value)}</div>"
        elif kind == "period":
            period = entry.value
            bits = []
            if period.label:
                bits.append(f"<span>{_e(period.label)}</span>")
            if period.start or period.end:
                bits.append(f"<span>{_e(period.start or '…')} – {_e(period.end or '…')}</span>")
            if period.comparison_label:
                bits.append(f"<span>Comparado con {_e(period.comparison_label)}</span>")
            html = f"<div class=\"{css}\">{''.join(bits)}</div>"
        else:  # list / chips
            html = f"<ul class=\"{css}\">" + "".join(f"<li>{_e(text)}</li>" for text in entry.value) + "</ul>"
        if entry.in_unavailable_section:  # the "no data" state stays visible whatever style was chosen
            html = self._pieces.unavailable(html)
        return html
