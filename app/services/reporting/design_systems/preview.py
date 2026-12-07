"""Preview a design system's showcase while editing it (HTML for the browser, PDF as the PDF adapter prints it).

    python -m app.services.reporting.design_systems.preview aklara-editorial --html out.html --pdf out.pdf

The PDF goes through ``WeasyPrintPdfRenderer``, so it gets the same print policies as a real report.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from . import DEFAULT_DESIGN_SYSTEM_ID, design_systems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("design_system", nargs="?", default=DEFAULT_DESIGN_SYSTEM_ID)
    parser.add_argument("--html", type=Path, help="write the showcase document here")
    parser.add_argument("--pdf", type=Path, help="print the showcase to this PDF")
    args = parser.parse_args(argv)
    if not args.html and not args.pdf:
        parser.error("give --html and/or --pdf")
    system = design_systems.get(args.design_system)
    html = system.showcase_document()
    if args.html:
        args.html.write_text(html, encoding="utf-8")
    if args.pdf:
        from ..pdf_renderer import WeasyPrintPdfRenderer
        args.pdf.write_bytes(asyncio.run(WeasyPrintPdfRenderer().render(html)))
    print(f"{system.ref} sha256={system.sha256[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
