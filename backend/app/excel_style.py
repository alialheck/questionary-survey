"""Shared openpyxl styling building blocks for every generated .xlsx export.

Both `questionnaire_export.py` (the blank questionnaire template) and
`kobo_scoring.py` (the scored-results workbook) build their own worksheets,
but should look like they came from the same, professionally designed
tool - one brand palette, one font, the same borders/banding/print setup.
Keeping those primitives here avoids drifting duplicates of the same
constants in both files.

Nothing here changes any *data* a workbook carries - only how it looks.
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

# ---------------------------------------------------------------------------
# Brand palette (mirrors the frontend's CSS tokens in css/style.css) and the
# workbook-wide font. Aptos is the current Microsoft 365 default (a modern,
# clean look); Excel/LibreOffice silently substitute a similar sans-serif
# font on machines that don't have it installed, so this never breaks - it
# just renders as Calibri-like there instead.
# ---------------------------------------------------------------------------
FONT_NAME = "Aptos"

NAVY_DARK = "FF003765"  # brand-700 - title banner
NAVY = "FF004883"  # brand-600 - column headers
TINT_BLUE = "FFEAF1FA"  # brand-50 - section/label columns, highlighted totals
TINT_GRAY = "FFF7F9FC"  # zebra striping on data rows
TINT_GREEN = "FFEAF7EE"  # scored / fillable-field highlight
TINT_AMBER = "FFFEF3C7"  # warnings (unmatched answers)
WHITE = "FFFFFFFF"
INK = "FF1E293B"
MUTED = "FF64748B"
AMBER_TEXT = "FF92400E"
BORDER_COLOR = "FFD9DEE7"

_THIN_SIDE = Side(style="thin", color=BORDER_COLOR)
THIN_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

# Excel's own built-in "red - yellow - green" 3-color scale preset, reused
# here so a spreadsheet person immediately recognises the convention.
_SCALE_RED = "FFF8696B"
_SCALE_YELLOW = "FFFFEB84"
_SCALE_GREEN = "FF63BE7B"


def fill(color: str) -> PatternFill:
    return PatternFill(start_color=color, end_color=color, fill_type="solid")


def title_font(size: int = 16) -> Font:
    return Font(name=FONT_NAME, size=size, bold=True, color=WHITE)


def subtitle_font(size: int = 10) -> Font:
    return Font(name=FONT_NAME, size=size, italic=True, color=WHITE)


def header_font(size: int = 11, color: str = WHITE) -> Font:
    return Font(name=FONT_NAME, size=size, bold=True, color=color)


def body_font(size: int = 11, bold: bool = False, italic: bool = False, color: str = INK) -> Font:
    return Font(name=FONT_NAME, size=size, bold=bold, italic=italic, color=color)


def clean_value(value):
    """Coerces a stray `None`/NaN/the literal strings "None"/"nan" down to a
    real `None`, which openpyxl writes as a genuinely empty cell - never the
    word "None" or "nan" printed out in a client-facing workbook."""
    if value is None:
        return None
    if isinstance(value, float) and value != value:  # NaN never equals itself
        return None
    if isinstance(value, str) and value.strip().lower() in ("none", "nan"):
        return None
    return value


def add_title_banner(
    ws: Worksheet,
    *,
    title: str,
    subtitle: str,
    last_col: int,
    title_row: int = 1,
    subtitle_row: int = 2,
) -> None:
    """A two-tone banner (dark title over a slightly lighter subtitle line),
    each merged across every column and centred in it, horizontally and
    vertically - the "this is an official document" header treatment, above
    the column headers themselves."""
    ws.merge_cells(start_row=title_row, start_column=1, end_row=title_row, end_column=last_col)
    title_cell = ws.cell(row=title_row, column=1, value=title)
    title_cell.font = title_font()
    title_cell.fill = fill(NAVY_DARK)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[title_row].height = 26

    ws.merge_cells(start_row=subtitle_row, start_column=1, end_row=subtitle_row, end_column=last_col)
    subtitle_cell = ws.cell(row=subtitle_row, column=1, value=subtitle)
    subtitle_cell.font = subtitle_font()
    subtitle_cell.fill = fill(NAVY_DARK)
    subtitle_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[subtitle_row].height = 18


def style_header_row(ws: Worksheet, row: int, last_col: int, *, wrap: bool = False, height: float = 22) -> None:
    for col in range(1, last_col + 1):
        cell = ws.cell(row=row, column=col)
        cell.font = header_font()
        cell.fill = fill(NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=wrap)
    ws.row_dimensions[row].height = height


def band_rows(
    ws: Worksheet,
    *,
    first_row: int,
    last_row: int,
    first_col: int,
    last_col: int,
    skip_cols: Iterable[int] = (),
) -> None:
    """Light zebra striping on every other data row, skipping any columns
    that already carry their own dedicated highlight (a merged section
    label, the Total Score column, ...) so those aren't washed out."""
    skip = set(skip_cols)
    for row in range(first_row, last_row + 1):
        if (row - first_row) % 2 == 0:
            continue
        for col in range(first_col, last_col + 1):
            if col in skip:
                continue
            ws.cell(row=row, column=col).fill = fill(TINT_GRAY)


def border_range(ws: Worksheet, *, first_row: int, last_row: int, first_col: int, last_col: int) -> None:
    """Thin borders on every cell in the range - including cells hidden
    under a merge, which is what makes the merged block's own edge draw
    correctly too."""
    for row in range(first_row, last_row + 1):
        for col in range(first_col, last_col + 1):
            ws.cell(row=row, column=col).border = THIN_BORDER


def add_score_color_scale(ws: Worksheet, *, column: int, first_row: int, last_row: int) -> None:
    """Red -> yellow -> green heat map over a score column, so low/medium/
    high results are readable at a glance without adding a new data value -
    Excel computes the levels itself, relative to whatever scores are
    actually in the sheet."""
    if last_row < first_row:
        return
    letter = get_column_letter(column)
    rule = ColorScaleRule(
        start_type="min", start_color=_SCALE_RED,
        mid_type="percentile", mid_value=50, mid_color=_SCALE_YELLOW,
        end_type="max", end_color=_SCALE_GREEN,
    )
    ws.conditional_formatting.add(f"{letter}{first_row}:{letter}{last_row}", rule)


def setup_print(ws: Worksheet, *, header_row: int, last_col: int, last_row: int, landscape: bool = True) -> None:
    """Clean-printing defaults: the header row repeats on every printed
    page, the table fits the page width, and margins leave room for a
    letterhead without the content looking cramped."""
    ws.page_setup.orientation = "landscape" if landscape else "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.6
    ws.page_margins.bottom = 0.5
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.print_area = f"A1:{get_column_letter(last_col)}{last_row}"


def estimate_wrapped_height(
    text: str,
    column_width: float,
    *,
    line_height_pt: float = 15.0,
    min_lines: int = 1,
    max_lines: int = 12,
) -> float:
    """A rough (not exact - openpyxl can't measure rendered text) estimate
    of how many lines a wrapped cell will need at a given column width, so
    row heights can be set automatically instead of clipping long text."""
    if not text:
        return min_lines * line_height_pt
    chars_per_line = max(int(column_width * 1.8), 10)
    wrapped_lines = math.ceil(len(text) / chars_per_line)
    explicit_lines = text.count("\n") + 1
    lines = max(min_lines, wrapped_lines, explicit_lines)
    return min(lines, max_lines) * line_height_pt


def autosize_by_content(
    ws: Worksheet,
    *,
    column: int,
    header: str,
    values: Sequence,
    min_width: int = 10,
    max_width: int = 40,
    padding: int = 2,
) -> None:
    """Sizes a column to its longest single line of real content (header or
    data), capped to a sane range - for short, uniform columns where a
    fixed width would either clip values or waste space. Long free-text
    columns that rely on wrapping instead should keep a fixed width."""
    longest = len(str(header)) if header else 0
    for value in values:
        if value in (None, ""):
            continue
        first_line = str(value).split("\n", 1)[0]
        longest = max(longest, len(first_line))
    width = min(max(longest + padding, min_width), max_width)
    ws.column_dimensions[get_column_letter(column)].width = width
