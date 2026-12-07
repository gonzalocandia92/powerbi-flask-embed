"""Print-only column groups for tables too wide for an A4 page.

On screen a wide table scrolls sideways; paper has no scrollbar, so WeasyPrint clips whatever passes the right
margin. Figures never wrap (``$ 136.709.460,00`` split over two lines is unreadable), so a table with many figure
columns has a minimum width wider than the page and no font size short of illegible fixes it.

``print_column_groups`` splits the data columns into consecutive groups that each fit the page next to the first
column, which every group repeats (it names the row). The renderer prints one table per group, one under the other,
and keeps the single scrolling table for the screen. Widths are estimated in characters of the table's print font
(8.75pt, set by the ``compact-type-scale`` print policy): deliberately cautious, a group too narrow costs a few
lines of paper, a group too wide is clipped.

Pure: no HTML, no CSS, no WeasyPrint. Columns and rows are plain values, so any renderer can reuse it.
"""
from __future__ import annotations

from typing import Iterable, Mapping, Sequence

# A4 content width at the table's print size, in characters: 680px measured / ~7.6px per character of figures
# with tabular digits, minus a safety margin for wide glyphs (W, M, $) and bold first columns.
PRINT_BUDGET_CHARS = 80
# Horizontal padding of a cell (4px + 6px... in the print policy), in characters.
CELL_PADDING_CHARS = 2
# A text cell wraps; the table gives it about this many characters before wrapping costs too many lines.
TEXT_COLUMN_CHARS = 16


def _longest_word(text: str) -> int:
    return max((len(word) for word in text.split()), default=0)


def column_width_chars(label: str, cells: Iterable[str], *, figure: bool) -> int:
    """Estimated print width of a column, padding included.

    Figures keep their whole length (they never wrap); text wraps, so it counts up to ``TEXT_COLUMN_CHARS`` but
    never less than its longest word. Headers always wrap between words.
    """
    cells = [str(cell).strip() for cell in cells]
    if figure:
        content = max((len(cell) for cell in cells), default=0)
    else:
        content = max((min(len(cell), TEXT_COLUMN_CHARS) for cell in cells), default=0)
        content = max(content, max((_longest_word(cell) for cell in cells), default=0))
    return max(content, _longest_word(label)) + CELL_PADDING_CHARS


def _fits(widths: Sequence[int], first: int, start: int, end: int, budget: int) -> bool:
    return first + sum(widths[start:end]) <= budget


def _even_chunks(count: int, parts: int) -> list[tuple[int, int]]:
    size, extra = divmod(count, parts)
    bounds, start = [], 0
    for index in range(parts):
        end = start + size + (1 if index < extra else 0)
        bounds.append((start, end))
        start = end
    return bounds


def print_column_groups(columns: Sequence[str], rows: Sequence[Mapping[str, str]], labels: Mapping[str, str],
                        figure_keys: Iterable[str], *, budget: int = PRINT_BUDGET_CHARS) -> list[list[str]]:
    """Column keys of each printed table, first column included in every group; one group if the table fits.

    Groups keep the original column order and are as even as the widths allow (8 data columns that need two
    tables print as 4 + 4, not 6 + 2). A single column wider than the page still gets its own group.
    """
    columns = list(columns)
    if len(columns) < 3:
        return [columns]
    figures = set(figure_keys)
    widths = [column_width_chars(labels[key], (row.get(key, "") for row in rows), figure=key in figures)
              for key in columns]
    if sum(widths) <= budget:
        return [columns]
    first, data_widths = widths[0], widths[1:]
    data = columns[1:]
    for parts in range(2, len(data) + 1):
        bounds = _even_chunks(len(data), parts)
        if all(_fits(data_widths, first, start, end, budget) or end - start == 1 for start, end in bounds):
            return [[columns[0], *data[start:end]] for start, end in bounds]
    return [[columns[0], key] for key in data]
