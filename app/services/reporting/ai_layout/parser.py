"""Strict parse of a layout fragment into a small tree (stdlib ``html.parser``; no third-party HTML library).

The parser only builds structure and reports what it cannot accept (unbalanced tags, comments, doctype…); WHAT is
allowed is the validator's job. Text keeps its decoded value (``&amp;`` -> ``&``): the expander escapes everything
it writes, so nothing from the model reaches the document unescaped.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

MAX_FRAGMENT_CHARS = 60_000
MAX_NODES = 1_500
MAX_DEPTH = 14
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    line: int
    children: list["Node | str"] = field(default_factory=list)

    def elements(self) -> list["Node"]:
        return [child for child in self.children if isinstance(child, Node)]

    def text(self) -> str:
        return "".join(child for child in self.children if isinstance(child, str))

    def classes(self) -> list[str]:
        return self.attrs.get("class", "").split()


class LayoutParseError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, 0)
        self.stack = [self.root]
        self.errors: list[str] = []
        self.count = 0

    def _error(self, message: str) -> None:
        if len(self.errors) < 20:
            self.errors.append(f"línea {self.getpos()[0]}: {message}")

    def _open(self, tag: str, attrs, *, closed: bool) -> None:
        self.count += 1
        if self.count > MAX_NODES:
            self._error(f"el layout tiene más de {MAX_NODES} elementos")
            return
        values: dict[str, str] = {}
        for name, value in attrs:
            if name in values:
                self._error(f"<{tag}> repite el atributo {name!r}")
            values[name] = value if value is not None else ""
        node = Node(tag, values, self.getpos()[0])
        self.stack[-1].children.append(node)
        if closed or tag in _VOID:
            return
        if len(self.stack) > MAX_DEPTH:
            self._error(f"el layout anida más de {MAX_DEPTH} niveles")
        self.stack.append(node)

    def handle_starttag(self, tag, attrs):
        self._open(tag, attrs, closed=False)

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs, closed=True)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if len(self.stack) > 1 and self.stack[-1].tag == tag:
            self.stack.pop()
            return
        self._error(f"</{tag}> no cierra el último elemento abierto (<{self.stack[-1].tag}>)")

    def handle_data(self, data):
        if data.strip():
            self.stack[-1].children.append(data)

    def handle_comment(self, data):
        self._error("no se permiten comentarios HTML")

    def handle_decl(self, decl):
        self._error("no se permiten declaraciones (<!DOCTYPE …>)")

    def handle_pi(self, data):
        self._error("no se permiten instrucciones de procesamiento")

    def unknown_decl(self, data):
        self._error("no se permiten secciones CDATA ni declaraciones")


def parse_layout(fragment: str) -> Node:
    """Fragment -> root node (``#root``). Raises ``LayoutParseError`` with every problem found."""
    if not isinstance(fragment, str) or not fragment.strip():
        raise LayoutParseError(["el layout está vacío"])
    if len(fragment) > MAX_FRAGMENT_CHARS:
        raise LayoutParseError([f"el layout supera {MAX_FRAGMENT_CHARS} caracteres"])
    builder = _TreeBuilder()
    builder.feed(fragment)
    builder.close()
    if len(builder.stack) > 1:
        open_tags = ", ".join(f"<{node.tag}> (línea {node.line})" for node in builder.stack[1:])
        builder.errors.append(f"elementos sin cerrar: {open_tags}")
    if builder.errors:
        raise LayoutParseError(builder.errors)
    return builder.root
