"""``manifest.json`` of a report design system: the machine-readable catalog (single source of truth).

A design system is a folder of files (``DESIGN.md``, ``components.md``, ``components.css``, ``tokens.json``,
``manifest.json``). The prose files are written for the model and for people; this manifest is what code reads.
Every class the layout validator accepts, every class the CSS may define and every text style the expander can
emit is declared here, once. Tests check the CSS and ``components.md`` against it (drift), so a class cannot be
added in one place and forgotten in another.

Three class buckets, disjoint:

* ``components``: what the MODEL may write (``class="k-…"``), with their modifiers and allowed children;
* ``text_styles``: classes the expander puts on ``<k-text as="…">`` (the model chooses ``as``, never the class);
* ``server_classes``: pieces the expander renders from report data (cards, bars, tables, attention…), with the
  markup of the renderer named by ``server_pieces`` (``html-v3`` by default, ``html-v5`` for drawn charts; see
  ``ai_layout.pieces``). The model never writes them. ``html-v3``'s names are kept on purpose: the WeasyPrint print
  policies (``weasyprint_print_styles``) were tuned for exactly these pieces and keep applying to them; ``html-v5``'s
  ``pz-`` names are outside those policies.

Pure: no Flask, no DB, no LLM. Strict models (``extra="forbid"``) like the report contracts.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MANIFEST_VERSION = "1"
LAYOUT_CONTRACT_V1 = "layout-v1"

# ``layout-v1`` reference tags: placeholders the model writes and the server expands from the FinalReport.
# Declared here (not in the layout contract module) because a manifest may name them as allowed children.
REFERENCE_TAGS: tuple[str, ...] = ("k-text", "k-metric", "k-block", "k-section", "k-attention", "k-methodology")

# Structural HTML elements a component may be written with (the contract's element allowlist).
STRUCTURAL_ELEMENTS: tuple[str, ...] = ("section", "div", "header", "aside", "figure", "h2", "h3", "p", "span")

# Shapes of the report texts a ``<k-text>`` can place: one line, paragraphs, the period, a bullet list, chips.
TEXT_KINDS: tuple[str, ...] = ("line", "paragraphs", "period", "list", "chips")
TextKind = Literal["line", "paragraphs", "period", "list", "chips"]
# Which elements can hold each text kind (paragraphs need a block container; lists need a <ul>).
_KIND_ELEMENTS = {"line": {"h1", "h2", "h3", "p", "div"}, "paragraphs": {"div"}, "period": {"div"},
                  "list": {"ul"}, "chips": {"ul"}}

SECTION_LAYOUTS: tuple[str, ...] = ("standard", "feature", "split")
MACRO_REF, MACRO_BLOCKS, MACRO_SECONDARY = "{{ref}}", "{{blocks}}", "{{secondary}}"

ClassName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:-{1,2}[a-z0-9]+)*$", max_length=60)]
ComponentName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,40}$")]
Summary = Annotated[str, Field(min_length=1, max_length=400)]
Element = Literal["section", "div", "header", "aside", "figure", "h2", "h3", "p", "span"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True, frozen=True)


class ManifestInfo(_Strict):
    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")]
    version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    description: Summary


class ManifestComponent(_Strict):
    """One thing the model may write. ``kind``: ``container`` holds children; ``label`` holds short free text
    (the only place free text is allowed); ``marker`` is always empty (a rule, a page break)."""
    name: ComponentName
    class_name: ClassName = Field(alias="class")
    kind: Literal["container", "label", "marker"]
    elements: Annotated[list[Element], Field(min_length=1)]
    modifiers: list[ClassName] = Field(default_factory=list)
    # Component names or reference tags. Empty for labels and markers.
    children: list[str] = Field(default_factory=list)
    # Exact number of child elements when the component needs one (a split has exactly two columns).
    child_count: int | None = Field(default=None, ge=1, le=12)
    # WeasyPrint does not split grids across pages: content inside a non-fragmentable component must be short.
    fragmentable: bool = True
    # Its content sits in a narrow column: server pieces that draw (SVG charts) use their narrow canvas inside it.
    narrow: bool = False
    summary: Summary

    @model_validator(mode="after")
    def _coherent(self) -> "ManifestComponent":
        if not self.class_name.startswith("k-"):
            raise ValueError(f"component {self.name!r}: model-facing classes use the 'k-' namespace")
        for modifier in self.modifiers:
            if not modifier.startswith(self.class_name + "--"):
                raise ValueError(f"component {self.name!r}: modifier {modifier!r} must start with "
                                 f"{self.class_name + '--'!r}")
        if self.kind != "container" and self.children:
            raise ValueError(f"component {self.name!r}: only containers have children")
        if self.kind == "container" and not self.children:
            raise ValueError(f"component {self.name!r}: a container must declare its allowed children")
        return self

    def classes(self) -> tuple[str, ...]:
        return (self.class_name, *self.modifiers)


class TextStyle(_Strict):
    """How a ``<k-text as="…">`` is presented: element and class chosen by the expander, never by the model."""
    as_: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,20}$")] = Field(alias="as")
    class_name: ClassName = Field(alias="class")
    element: Literal["h1", "h2", "h3", "p", "div", "ul"]
    accepts: Annotated[list[TextKind], Field(min_length=1)]
    summary: Summary

    @model_validator(mode="after")
    def _element_fits(self) -> "TextStyle":
        for kind in self.accepts:
            if self.element not in _KIND_ELEMENTS[kind]:
                raise ValueError(f"text style {self.as_!r}: a <{self.element}> cannot hold {kind!r} text")
        return self


class SectionMacros(_Strict):
    """Layout written in the layout language itself that ``<k-section ref=… layout=…>`` expands to (before
    validation). ``{{ref}}`` is the section ref; ``{{blocks}}`` / ``{{secondary}}`` its block references.
    Keeps the expander free of any design system's class names."""
    standard: Annotated[str, Field(min_length=1, max_length=2000)]
    feature: Annotated[str, Field(min_length=1, max_length=2000)]
    split: Annotated[str, Field(min_length=1, max_length=2000)]

    @model_validator(mode="after")
    def _placeholders(self) -> "SectionMacros":
        for layout in SECTION_LAYOUTS:
            template = getattr(self, layout)
            if MACRO_REF not in template:
                raise ValueError(f"section macro {layout!r} must contain {MACRO_REF}")
            if template.count(MACRO_BLOCKS) != 1:
                raise ValueError(f"section macro {layout!r} must contain {MACRO_BLOCKS} exactly once")
            secondary = template.count(MACRO_SECONDARY)
            if layout == "standard" and secondary:
                raise ValueError("the standard section macro has no secondary column")
            if layout != "standard" and secondary != 1:
                raise ValueError(f"section macro {layout!r} must contain {MACRO_SECONDARY} exactly once")
        return self

    def for_layout(self, layout: str) -> str:
        return getattr(self, layout)


class ColumnLimits(_Strict):
    """Content that may sit inside a non-fragmentable component (grids are not split across PDF pages)."""
    max_table_rows: int = Field(default=8, ge=1, le=50)
    max_chart_items: int = Field(default=8, ge=1, le=50)
    max_list_items: int = Field(default=8, ge=1, le=50)
    # Width, not height: a column is narrower than the page, so a table with more columns would print clipped.
    max_table_columns: int = Field(default=4, ge=1, le=30)


class DesignSystemManifest(_Strict):
    manifest_version: Literal["1"] = MANIFEST_VERSION
    design_system: ManifestInfo
    layout_contract: Literal["layout-v1"] = LAYOUT_CONTRACT_V1
    # What the model may place at the top level of the document (component names or reference tags).
    root_children: Annotated[list[str], Field(min_length=1)]
    components: Annotated[list[ManifestComponent], Field(min_length=1)]
    text_styles: Annotated[list[TextStyle], Field(min_length=1)]
    server_classes: Annotated[list[ClassName], Field(min_length=1)]
    # Which renderer's markup the server pieces use (an id of ``ai_layout.pieces``; checked when expanding).
    server_pieces: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{1,20}$")] = "html-v3"
    section_macros: SectionMacros
    column_limits: ColumnLimits = Field(default_factory=ColumnLimits)

    @model_validator(mode="after")
    def _coherent(self) -> "DesignSystemManifest":
        names = [component.name for component in self.components]
        if len(set(names)) != len(names):
            raise ValueError("component names must be unique")
        styles = [style.as_ for style in self.text_styles]
        if len(set(styles)) != len(styles):
            raise ValueError("text style 'as' values must be unique")
        buckets = {
            "components": [c for component in self.components for c in component.classes()],
            "text_styles": [style.class_name for style in self.text_styles],
            "server_classes": list(self.server_classes),
        }
        seen: dict[str, str] = {}
        for bucket, classes in buckets.items():
            for css_class in classes:
                if css_class in seen:
                    raise ValueError(f"class {css_class!r} is declared twice ({seen[css_class]} and {bucket})")
                seen[css_class] = bucket
        known_children = set(names) | set(REFERENCE_TAGS)
        unknown_root = sorted(set(self.root_children) - known_children)
        if unknown_root:
            raise ValueError(f"unknown root_children {unknown_root}")
        for component in self.components:
            unknown = sorted(set(component.children) - known_children)
            if unknown:
                raise ValueError(f"component {component.name!r}: unknown children {unknown}")
        covered = {kind for style in self.text_styles for kind in style.accepts}
        if missing := [kind for kind in TEXT_KINDS if kind not in covered]:
            raise ValueError(f"no text style accepts {missing}: those report texts could not be placed")
        return self

    # -- lookups (validator and expander read these; nobody repeats the lists) ------------------------------
    def component(self, name: str) -> ManifestComponent | None:
        return next((component for component in self.components if component.name == name), None)

    def component_for_class(self, css_class: str) -> ManifestComponent | None:
        return next((component for component in self.components if css_class in component.classes()), None)

    def text_style(self, as_: str) -> TextStyle | None:
        return next((style for style in self.text_styles if style.as_ == as_), None)

    def model_classes(self) -> frozenset[str]:
        """Classes the model may write."""
        return frozenset(css_class for component in self.components for css_class in component.classes())

    def label_classes(self) -> frozenset[str]:
        return frozenset(c for component in self.components if component.kind == "label" for c in component.classes())

    def all_classes(self) -> frozenset[str]:
        """Every class a document of this design system may contain (what ``components.css`` must define)."""
        return (self.model_classes() | frozenset(style.class_name for style in self.text_styles)
                | frozenset(self.server_classes))
