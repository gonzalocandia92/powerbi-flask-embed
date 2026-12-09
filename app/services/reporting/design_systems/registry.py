"""Design systems as folders of files, loaded and validated by ``DesignSystemRegistry``.

    design_systems/<id>/
        manifest.json     machine catalog (``manifest.DesignSystemManifest``)
        tokens.json       colors / typography / geometry, validated by building a ``ReportTheme``
        components.css    the stylesheet (every class of the manifest, nothing else)
        DESIGN.md         identity and composition criteria (read by the model)
        components.md     component catalog in prose (read by the model)
        showcase.html     body fragment using every class: the visual reference, rendered in tests
        examples/         optional ``<name>.json`` (FinalReport) + ``<name>.html`` (layout) pairs, few-shot

Adding a design system = adding a folder; no renderer, writer or registry code changes. A loaded
``DesignSystem`` is immutable and identified by ``id@version`` plus the ``sha256`` of its files, which the
artifacts that use it record (an edit that forgot to bump ``version`` still changes the hash).

Pure: reads files under its root and nothing else (no Flask, no DB, no environment, no network).
"""
from __future__ import annotations

import hashlib
import logging
import json
import re
import threading
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..report_fonts import REPORT_CSP, font_faces_css
from ..report_theme import ReportTheme
from .manifest import DesignSystemManifest

LOG = logging.getLogger(__name__)

DEFAULT_ROOT = Path(__file__).resolve().parent

MANIFEST_FILE = "manifest.json"
TOKENS_FILE = "tokens.json"
CSS_FILE = "components.css"
DESIGN_FILE = "DESIGN.md"
COMPONENTS_FILE = "components.md"
SHOWCASE_FILE = "showcase.html"
EXAMPLES_DIR = "examples"
REQUIRED_FILES = (MANIFEST_FILE, TOKENS_FILE, CSS_FILE, DESIGN_FILE, COMPONENTS_FILE, SHOWCASE_FILE)

# Placeholder in components.css for the theme breakpoint (CSS variables are not allowed in media queries).
BREAKPOINT_PLACEHOLDER = "BREAKPOINT"

FOOTER_TEXT = "Informe generado automáticamente por KLARA a partir de datos analíticos verificados."
_CSP = REPORT_CSP
_HASHED_SUFFIXES = (".json", ".css", ".md", ".html")


class DesignSystemError(ValueError):
    """Base: a design system cannot be resolved or is not valid."""


class UnknownDesignSystemError(DesignSystemError):
    pass


class InvalidDesignSystemError(DesignSystemError):
    pass


@dataclass(frozen=True)
class DesignExample:
    name: str
    final_report_json: str
    layout_html: str


@dataclass(frozen=True)
class DesignSystem:
    id: str
    version: str
    sha256: str
    manifest: DesignSystemManifest
    theme: ReportTheme
    css: str               # components.css as stored (with the BREAKPOINT placeholder)
    design_md: str
    components_md: str
    showcase_html: str
    examples: tuple[DesignExample, ...] = ()

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    def provenance(self) -> dict[str, str]:
        """What an artifact records about the design system that produced it."""
        return {"id": self.id, "version": self.version, "sha256": self.sha256}

    def stylesheet(self) -> str:
        """Theme variables + components.css, ready for a ``<style>`` element. Deterministic."""
        return self.theme.css_variables() + self.css.replace(BREAKPOINT_PLACEHOLDER, str(self.theme.breakpoint_px))

    def font_faces(self) -> str:
        """``@font-face`` rules for the embedded families the tokens name (``report_fonts``); ``""`` if none."""
        return font_faces_css(self.theme.font_body, self.theme.font_display)

    def document(self, body_html: str, *, title: str) -> str:
        """The page shell around an already safe ``body_html``: same head, CSP and footer as html-v3/v4.

        ``body_html`` must come from the expander (or from this design system's own showcase), never from
        a model or a request directly: this method does not sanitize it.
        """
        return (
            "<!DOCTYPE html>\n<html lang=\"es\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{_CSP}\">"
            f"<title>{escape(title, quote=True)}</title><style>{self.font_faces()}{self.stylesheet()}</style></head>"
            f"<body><main class=\"doc\">{body_html}<footer>{FOOTER_TEXT}</footer></main></body></html>\n"
        )

    def showcase_document(self) -> str:
        return self.document(self.showcase_html, title=f"{self.manifest.design_system.name} — showcase")


def _read_text(path: Path) -> str:
    # Line endings are normalized so a checkout with CRLF (Windows) hashes like the LF one in production.
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def content_sha256(folder: Path) -> str:
    """Hash of every text file of a design system (relative path + normalized content), order-independent."""
    digest = hashlib.sha256()
    files = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix in _HASHED_SUFFIXES)
    for path in files:
        digest.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        digest.update(_read_text(path).encode("utf-8") + b"\0")
    return digest.hexdigest()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise InvalidDesignSystemError(f"{path.name} is not valid JSON: {exc}") from exc


def _load_examples(folder: Path) -> tuple[DesignExample, ...]:
    directory = folder / EXAMPLES_DIR
    if not directory.is_dir():
        return ()
    examples = []
    for report in sorted(directory.glob("*.json")):
        layout = report.with_suffix(".html")
        if not layout.is_file():
            raise InvalidDesignSystemError(f"example {report.stem!r} has no {layout.name}")
        examples.append(DesignExample(report.stem, _read_text(report), _read_text(layout)))
    orphans = sorted(p.stem for p in directory.glob("*.html") if not p.with_suffix(".json").is_file())
    if orphans:
        raise InvalidDesignSystemError(f"example layouts without a FinalReport: {orphans}")
    return tuple(examples)


def load_design_system(folder: Path) -> DesignSystem:
    """Read and validate one design system folder. Raises ``InvalidDesignSystemError``."""
    missing = [name for name in REQUIRED_FILES if not (folder / name).is_file()]
    if missing:
        raise InvalidDesignSystemError(f"design system {folder.name!r} is missing {missing}")
    try:
        manifest = DesignSystemManifest.model_validate(_load_json(folder / MANIFEST_FILE))
    except ValidationError as exc:
        raise InvalidDesignSystemError(f"invalid manifest in {folder.name!r}: {exc}") from exc
    info = manifest.design_system
    if info.id != folder.name:
        raise InvalidDesignSystemError(f"manifest id {info.id!r} does not match its folder {folder.name!r}")
    tokens = _load_json(folder / TOKENS_FILE)
    if not isinstance(tokens, dict) or "theme_id" in tokens:
        raise InvalidDesignSystemError("tokens.json must be an object without 'theme_id' (the folder names it)")
    try:
        theme = ReportTheme(theme_id=info.id, **tokens)
    except (TypeError, ValueError) as exc:
        raise InvalidDesignSystemError(f"invalid tokens in {folder.name!r}: {exc}") from exc
    css = _read_text(folder / CSS_FILE)
    if re.search(r"@import|url\s*\(|expression\s*\(", css, re.I):
        raise InvalidDesignSystemError("components.css cannot load external resources")
    return DesignSystem(
        id=info.id, version=info.version, sha256=content_sha256(folder), manifest=manifest, theme=theme, css=css,
        design_md=_read_text(folder / DESIGN_FILE), components_md=_read_text(folder / COMPONENTS_FILE),
        showcase_html=_read_text(folder / SHOWCASE_FILE), examples=_load_examples(folder),
    )


class DesignSystemRegistry:
    """``id -> DesignSystem`` over a root folder. Lazy, cached and thread-safe; instantiable in tests."""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self._cache: dict[str, DesignSystem] = {}
        self._lock = threading.Lock()

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(p.name for p in self.root.iterdir() if p.is_dir() and (p / MANIFEST_FILE).is_file()))

    def get(self, design_system_id: str | None) -> DesignSystem:
        if not design_system_id or design_system_id not in self.ids():
            raise UnknownDesignSystemError(f"Unknown design system: {design_system_id!r}")
        with self._lock:
            if design_system_id not in self._cache:
                self._cache[design_system_id] = load_design_system(self.root / design_system_id)
            return self._cache[design_system_id]

    def options(self) -> list[dict[str, str]]:
        """``[{id, name, version}]`` of every design system that loads, for a selector. A broken folder is left
        out (and logged) instead of breaking the screen that lists them; picking it would fail anyway."""
        found = []
        for design_system_id in self.ids():
            try:
                system = self.get(design_system_id)
            except DesignSystemError:
                LOG.warning("[DesignSystems] %s does not load; not offered", design_system_id, exc_info=True)
                continue
            found.append({"id": system.id, "name": system.manifest.design_system.name, "version": system.version})
        return found


design_systems = DesignSystemRegistry()
