"""Font faces that travel inside the report HTML, so the page and its PDF look the same anywhere.

A report is one self-contained file: its CSP allows ``data:`` URLs only, and the PDF renderer fetches nothing
else. A family listed in ``EMBEDDED_FAMILIES`` is therefore inlined as ``@font-face`` rules with base64 data
whenever a theme names it in a font stack; any other family (Inter, Georgia, system fonts) is left to the
reader's machine or to the PDF image, as before.

The files live in ``fonts/`` next to this module, subset to the Latin range the reports use (see its README).
Adding a family = dropping its files there and registering them below; renderers and themes do not change.

Pure: reads files under ``fonts/`` and nothing else. Results are cached per process.
"""
from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

FONT_DIR = Path(__file__).resolve().parent / "fonts"

# CSP of a report page: inline styles, and images and fonts only as data URLs.
REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"

# family name (as written in a font stack) -> ((CSS weight, file name), ...)
EMBEDDED_FAMILIES: dict[str, tuple[tuple[int, str], ...]] = {
    "Fraunces": ((500, "Fraunces-Medium.ttf"), (600, "Fraunces-SemiBold.ttf")),
}


def stack_families(stack: str) -> tuple[str, ...]:
    """``"Fraunces, Georgia, 'Times New Roman', serif"`` -> ``("Fraunces", "Georgia", "Times New Roman", "serif")``."""
    return tuple(name.strip().strip("'\"") for name in stack.split(",") if name.strip())


@lru_cache(maxsize=None)
def _family_faces(family: str) -> str:
    rules = []
    for weight, file_name in EMBEDDED_FAMILIES[family]:
        data = base64.b64encode((FONT_DIR / file_name).read_bytes()).decode("ascii")
        rules.append(f"@font-face{{font-family:'{family}';font-style:normal;font-weight:{weight};"
                     f"font-display:swap;src:url(data:font/ttf;base64,{data}) format('truetype')}}")
    return "".join(rules)


def font_faces_css(*stacks: str) -> str:
    """``@font-face`` rules for every embedded family named in ``stacks`` (each once, in order); ``""`` if none."""
    seen: list[str] = []
    for stack in stacks:
        for family in stack_families(stack):
            if family in EMBEDDED_FAMILIES and family not in seen:
                seen.append(family)
    return "".join(_family_faces(family) for family in seen)
