"""``LayoutValidator``: does a layout fragment obey ``layout-v1`` and its design system? (deterministic, pure)

Checks, in order (every error is collected and phrased so the model can repair it):

1. parse (``parser``): balanced tags, no comments / doctype, size and depth limits;
2. ``<k-section>`` macros are expanded into the layout language (``manifest.section_macros``) and then checked
   like anything the model wrote;
3. structure: element allowlist, only ``class`` on structural elements, classes from the manifest (one component
   per element, base class + its modifiers), element allowed for the component, component allowed in its parent,
   exact child counts, no stray text outside labels;
4. labels: short free text, no digits, a cap per document;
5. references: known ref, right tag for its kind, ``as`` / ``variant`` valid, no children;
6. column limits: long tables / charts / lists cannot sit inside a non-fragmentable component (grid, split, col);
7. coverage: every required piece placed exactly once, nothing placed twice.

The result (``ValidatedLayout``) is what the expander accepts: it cannot be built from an unchecked fragment.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from ..design_systems import DesignSystem, REFERENCE_TAGS, STRUCTURAL_ELEMENTS
from ..design_systems.manifest import (
    MACRO_BLOCKS, MACRO_REF, MACRO_SECONDARY, SECTION_LAYOUTS, ManifestComponent,
)
from .catalog import TAG_KINDS, ReferenceCatalog, block_lengths
from .parser import LayoutParseError, Node, parse_layout

MAX_ERRORS = 40
MAX_LABELS = 20
MAX_LABEL_CHARS = 80
METRIC_VARIANTS = ("hero", "strip", "card")
_REF_ATTRS = {"k-text": {"ref", "as"}, "k-metric": {"ref", "variant"}, "k-block": {"ref"},
              "k-attention": {"ref"}, "k-methodology": {"ref"}, "k-section": {"ref", "layout"}}
_DIGIT = re.compile(r"\d")
_LIMIT_NAMES = {"table_rows": ("max_table_rows", "filas"), "table_columns": ("max_table_columns", "columnas"),
                "chart_items": ("max_chart_items", "barras"),
                "list_items": ("max_list_items", "ítems")}


class LayoutValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__(f"{len(errors)} error(es) de layout: " + "; ".join(errors[:5]))
        self.errors = errors


@dataclass(frozen=True)
class ValidatedLayout:
    """A layout that passed every check, with its macros expanded. Only ``LayoutValidator`` builds it."""
    root: Node = field(repr=False)
    catalog: ReferenceCatalog = field(repr=False)
    design_system_ref: str
    placements: dict[str, int]


class _Errors(list):
    def add(self, message: str) -> None:
        if len(self) < MAX_ERRORS:
            self.append(message)


class LayoutValidator:
    def __init__(self, design_system: DesignSystem):
        self.system = design_system
        self.manifest = design_system.manifest
        self._model_classes = self.manifest.model_classes()

    def validate(self, fragment: str, catalog: ReferenceCatalog) -> ValidatedLayout:
        """Raises ``LayoutValidationError`` with every problem found."""
        try:
            root = parse_layout(fragment)
        except LayoutParseError as exc:
            raise LayoutValidationError(exc.errors) from None
        errors = _Errors()
        self._expand_sections(root, catalog, errors)
        placements: Counter[str] = Counter()
        labels = [0]
        self._children(root, None, "documento", catalog, errors, placements, labels, in_columns=False)
        if labels[0] > MAX_LABELS:
            errors.add(f"hay {labels[0]} rótulos (k-kicker/k-label); el máximo es {MAX_LABELS}")
        self._coverage(catalog, placements, errors)
        if errors:
            raise LayoutValidationError(list(errors))
        return ValidatedLayout(root, catalog, self.system.ref, dict(placements))

    # -- <k-section> macros ------------------------------------------------------------------------------------
    def _expand_sections(self, node: Node, catalog: ReferenceCatalog, errors: _Errors) -> None:
        expanded: list[Node | str] = []
        for child in node.children:
            if isinstance(child, Node) and child.tag == "k-section":
                expanded.extend(self._section_macro(child, catalog, errors))
                continue
            if isinstance(child, Node):
                self._expand_sections(child, catalog, errors)
            expanded.append(child)
        node.children = expanded

    def _section_macro(self, node: Node, catalog: ReferenceCatalog, errors: _Errors) -> list[Node | str]:
        where = f"<k-section> (línea {node.line})"
        if extra := sorted(set(node.attrs) - _REF_ATTRS["k-section"]):
            errors.add(f"{where}: atributos no permitidos {extra}")
        if node.children:
            errors.add(f"{where}: no lleva contenido; cerralo vacío (<k-section … />)")
        section = catalog.section(node.attrs.get("ref", ""))
        if section is None:
            errors.add(f"{where}: ref {node.attrs.get('ref')!r} no es una sección del informe")
            return []
        layout = node.attrs.get("layout") or section.layout
        if layout not in SECTION_LAYOUTS:
            errors.add(f"{where}: layout {layout!r} no existe (usá {', '.join(SECTION_LAYOUTS)})")
            return []
        blocks, secondary = list(section.blocks), list(section.secondary)
        if layout == "standard" or not secondary:  # one column: the complement follows the main content
            layout, blocks, secondary = "standard", blocks + secondary, []
        template = self.manifest.section_macros.for_layout(layout)
        html = (template.replace(MACRO_REF, section.ref)
                .replace(MACRO_BLOCKS, "".join(f'<k-block ref="{ref}"></k-block>' for ref in blocks))
                .replace(MACRO_SECONDARY, "".join(f'<k-block ref="{ref}"></k-block>' for ref in secondary)))
        try:
            macro = parse_layout(html)
        except LayoutParseError as exc:  # a design-system bug, not the model's
            errors.add(f"{where}: la macro de sección '{layout}' del design system es inválida ({exc})")
            return []
        _relocate(macro, node.line)
        return macro.children

    # -- structure ---------------------------------------------------------------------------------------------
    def _children(self, node: Node, component: ManifestComponent | None, path: str, catalog, errors, placements,
                  labels, *, in_columns: bool) -> None:
        allowed = self.manifest.root_children if component is None else component.children
        if component is not None and component.child_count is not None:
            count = len(node.elements())
            if count != component.child_count:
                errors.add(f"{path}: necesita exactamente {component.child_count} hijos y tiene {count}")
        for child in node.children:
            if isinstance(child, str):
                errors.add(f"{path}: texto suelto ({_clip(child)!r}). El texto del informe va con <k-text>; "
                           f"el texto propio solo en k-kicker o k-label")
                continue
            if child.tag in REFERENCE_TAGS:
                self._reference(child, allowed, path, catalog, errors, placements, in_columns=in_columns)
            else:
                self._element(child, allowed, path, catalog, errors, placements, labels, in_columns=in_columns)

    def _element(self, node: Node, allowed, path, catalog, errors, placements, labels, *, in_columns) -> None:
        where = f"{path} > <{node.tag}> (línea {node.line})"
        if node.tag not in STRUCTURAL_ELEMENTS:
            errors.add(f"{where}: elemento no permitido; usá {', '.join(STRUCTURAL_ELEMENTS)} o una referencia k-*")
            return
        if extra := sorted(set(node.attrs) - {"class"}):
            errors.add(f"{where}: solo se permite el atributo class (sobra {', '.join(extra)})")
        classes = node.classes()
        if not classes:
            errors.add(f"{where}: necesita la clase de un componente del catálogo")
            return
        unknown = [c for c in classes if c not in self._model_classes]
        if unknown:
            errors.add(f"{where}: clases fuera del catálogo {unknown}")
            return
        components = {self.manifest.component_for_class(c).name for c in classes}
        if len(components) != 1 or len(set(classes)) != len(classes):
            errors.add(f"{where}: un elemento es un solo componente (clase base + sus modificadores), sin repetir")
            return
        component = self.manifest.component(components.pop())
        where = f"{path} > {component.name} (línea {node.line})"
        if component.class_name not in classes:
            errors.add(f"{where}: los modificadores van junto a la clase base {component.class_name!r}")
        if node.tag not in component.elements:
            errors.add(f"{where}: se escribe con {', '.join(f'<{e}>' for e in component.elements)}, no <{node.tag}>")
        if component.name not in allowed:
            errors.add(f"{where}: no puede ir dentro de {path.rsplit(' > ', 1)[-1]}")
        if component.kind == "marker":
            if node.children:
                errors.add(f"{where}: es un marcador y va vacío")
            return
        if component.kind == "label":
            labels[0] += 1
            if node.elements():
                errors.add(f"{where}: un rótulo solo lleva texto")
            text = " ".join(node.text().split())
            if not text:
                errors.add(f"{where}: el rótulo está vacío")
            elif len(text) > MAX_LABEL_CHARS:
                errors.add(f"{where}: el rótulo supera {MAX_LABEL_CHARS} caracteres")
            elif _DIGIT.search(text):
                errors.add(f"{where}: el texto propio no puede tener dígitos ({text!r}); las cifras van con referencias")
            return
        self._children(node, component, f"{path} > {component.name}", catalog, errors, placements, labels,
                       in_columns=in_columns or not component.fragmentable)

    # -- references --------------------------------------------------------------------------------------------
    def _reference(self, node: Node, allowed, path, catalog, errors, placements, *, in_columns) -> None:
        ref = node.attrs.get("ref", "")
        where = f"{path} > <{node.tag} ref={ref!r}> (línea {node.line})"
        if node.tag == "k-section":  # only reachable inside a macro (sections are expanded beforehand)
            errors.add(f"{where}: una sección no puede contener otra sección")
            return
        if node.tag not in allowed:
            errors.add(f"{where}: no puede ir dentro de {path.rsplit(' > ', 1)[-1]}")
        if extra := sorted(set(node.attrs) - _REF_ATTRS[node.tag]):
            errors.add(f"{where}: atributos no permitidos {extra}")
        if node.children:
            errors.add(f"{where}: una referencia va vacía; el sistema completa su contenido")
        entry = catalog.get(ref)
        if entry is None:
            errors.add(f"{where}: la referencia no existe en este informe")
            return
        if entry.kind not in TAG_KINDS[node.tag]:
            right = next(tag for tag, kinds in TAG_KINDS.items() if entry.kind in kinds)
            errors.add(f"{where}: esta referencia se ubica con <{right}>")
            return
        if node.tag == "k-text":
            style = self.manifest.text_style(node.attrs.get("as", ""))
            if style is None:
                names = ", ".join(s.as_ for s in self.manifest.text_styles)
                errors.add(f"{where}: as={node.attrs.get('as')!r} no existe (usá {names})")
            elif entry.kind not in style.accepts:
                fitting = ", ".join(s.as_ for s in self.manifest.text_styles if entry.kind in s.accepts)
                errors.add(f"{where}: as={style.as_!r} no sirve para este texto; usá {fitting}")
        if node.tag == "k-metric" and node.attrs.get("variant", "strip") not in METRIC_VARIANTS:
            errors.add(f"{where}: variant debe ser {', '.join(METRIC_VARIANTS)}")
        if in_columns and node.tag == "k-block":
            for what, count in block_lengths(entry.value):
                limit_name, noun = _LIMIT_NAMES[what]
                limit = getattr(self.manifest.column_limits, limit_name)
                if count > limit:
                    why = ("no entra a lo ancho de una columna" if what == "table_columns"
                           else "no se parten entre páginas")
                    errors.add(f"{where}: tiene {count} {noun} y dentro de columnas o grillas el máximo es {limit} "
                               f"({why}); ubicalo a ancho completo")
        for atomic in entry.atomic:
            placements[atomic] += 1

    # -- coverage ----------------------------------------------------------------------------------------------
    @staticmethod
    def _coverage(catalog: ReferenceCatalog, placements: Counter, errors: _Errors) -> None:
        for ref in catalog.required_atomic():
            if placements[ref] == 0:
                entry = catalog.get(ref)
                errors.add(f"falta ubicar {ref!r} ({entry.preview}); cada pieza del informe aparece una vez")
        for ref, count in sorted(placements.items()):
            if count > 1:
                errors.add(f"{ref!r} aparece {count} veces; cada pieza del informe aparece exactamente una vez")


def _relocate(node: Node, line: int) -> None:
    for child in node.elements():
        child.line = line
        _relocate(child, line)


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 40 else text[:39] + "…"
