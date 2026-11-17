"""Builds a downloadable .xlsx questionnaire from a chosen set of questions,
each row carrying its suggested answer choices straight from the workbook.

Layout: a two-line branded title banner, the column headers, then one row
per question. Sector and Indicator Group are merged down consecutive rows
(mirroring the source workbook's own layout) and tinted as section labels;
Response is left blank for the respondent, highlighted as a fillable field.
"""

from datetime import datetime
from io import BytesIO
from typing import Dict, List

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Side
from openpyxl.utils import get_column_letter

from . import excel_style as style
from .indicator_models import IndicatorQuestion

_HEADERS = ["Sector", "Indicator Group", "Indicator", "Question", "Suggested Answer Choices", "Response"]

# Column indices (1-based) - named so the layout logic below reads clearly.
_COL_SECTOR, _COL_GROUP, _COL_INDICATOR, _COL_QUESTION, _COL_CHOICES, _COL_RESPONSE = range(1, 7)

_TITLE_ROW = 1
_SUBTITLE_ROW = 2
_HEADER_ROW = 3
_FIRST_DATA_ROW = 4

_RESPONSE_SIDE = Side(style="dashed", color=style.NAVY)
_RESPONSE_BORDER = Border(left=_RESPONSE_SIDE, right=_RESPONSE_SIDE, top=_RESPONSE_SIDE, bottom=_RESPONSE_SIDE)


def _choices_text(q: IndicatorQuestion) -> str:
    if q.answer_type in ("single_choice", "multi_choice"):
        return "\n".join(q.suggested_answers)
    if q.hint:
        return f"({q.hint})"
    return ""


def _merge_repeated_runs(ws, column: int, keys: List, start_row: int) -> None:
    """Merges consecutive data rows (starting at `start_row`) whose `keys`
    entry is identical into a single cell, spanning the run, with the label
    centered - and tinted/bolded as a section label."""
    run_start = 0  # index into `keys`
    for i in range(1, len(keys) + 1):
        if i < len(keys) and keys[i] == keys[run_start]:
            continue
        run_end = i - 1
        if run_end > run_start:
            first_row = run_start + start_row
            last_row = run_end + start_row
            ws.merge_cells(start_row=first_row, start_column=column, end_row=last_row, end_column=column)
        run_start = i

    for i in range(len(keys)):
        cell = ws.cell(row=i + start_row, column=column)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.font = style.body_font(bold=True, color=style.NAVY)
        cell.fill = style.fill(style.TINT_BLUE)


def build_workbook(
    questions: List[IndicatorQuestion],
    sector_names: Dict[str, str],
    group_names: Dict[str, str],
) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Questionnaire"

    last_col = len(_HEADERS)
    last_row = _FIRST_DATA_ROW + len(questions) - 1

    style.add_title_banner(
        ws,
        title="Amel Association — Questionnaire",
        subtitle=f"Generated on {datetime.now():%B %d, %Y} · {len(questions)} question(s)",
        last_col=last_col,
        title_row=_TITLE_ROW,
        subtitle_row=_SUBTITLE_ROW,
    )

    for col, text in enumerate(_HEADERS, start=1):
        ws.cell(row=_HEADER_ROW, column=col, value=text)
    style.style_header_row(ws, _HEADER_ROW, last_col, wrap=True, height=26)

    for offset, q in enumerate(questions):
        row = _FIRST_DATA_ROW + offset
        ws.cell(row=row, column=_COL_SECTOR, value=style.clean_value(sector_names.get(q.sector_id, q.sector_id)))
        ws.cell(row=row, column=_COL_GROUP, value=style.clean_value(group_names.get(q.indicator_group_id, q.indicator_group_id)))
        ws.cell(row=row, column=_COL_INDICATOR, value=style.clean_value(q.indicator))
        ws.cell(row=row, column=_COL_QUESTION, value=style.clean_value(q.text))
        ws.cell(row=row, column=_COL_CHOICES, value=style.clean_value(_choices_text(q)) or None)
        response_cell = ws.cell(row=row, column=_COL_RESPONSE, value=None)  # left blank for the respondent
        response_cell.fill = style.fill(style.TINT_GREEN)
        response_cell.border = _RESPONSE_BORDER

    # Body alignment + font, applied uniformly before the section-column
    # merge/tint pass overrides columns 1-2 with their own look.
    for row in ws.iter_rows(min_row=_FIRST_DATA_ROW, max_row=last_row, min_col=1, max_col=last_col):
        for cell in row:
            cell.font = style.body_font()
            if cell.alignment.horizontal is None:
                cell.alignment = Alignment(wrap_text=True, vertical="top")

    # Mirror the source workbook's own layout: consecutive rows that share
    # the same sector (or the same sector AND indicator group) are merged
    # into one cell - like the source, not a blank-looking repeat.
    _merge_repeated_runs(ws, column=_COL_SECTOR, keys=[q.sector_id for q in questions], start_row=_FIRST_DATA_ROW)
    _merge_repeated_runs(
        ws,
        column=_COL_GROUP,
        keys=[(q.sector_id, q.indicator_group_id) for q in questions],
        start_row=_FIRST_DATA_ROW,
    )

    # Zebra striping on the columns that aren't already a dedicated color
    # (the merged section labels, and the always-green Response field).
    style.band_rows(
        ws,
        first_row=_FIRST_DATA_ROW,
        last_row=last_row,
        first_col=1,
        last_col=last_col,
        skip_cols=(_COL_SECTOR, _COL_GROUP, _COL_RESPONSE),
    )

    # Short, uniform columns auto-size to their content; the two long-text
    # columns keep a fixed, generous width and rely on wrapping instead -
    # letting a single long question or choice list drive the column width
    # would make the whole sheet awkwardly wide.
    style.autosize_by_content(
        ws, column=_COL_SECTOR, header=_HEADERS[0], values=[c.value for c in ws[get_column_letter(_COL_SECTOR)][_FIRST_DATA_ROW - 1:]], min_width=14, max_width=26,
    )
    style.autosize_by_content(
        ws, column=_COL_GROUP, header=_HEADERS[1], values=[c.value for c in ws[get_column_letter(_COL_GROUP)][_FIRST_DATA_ROW - 1:]], min_width=16, max_width=28,
    )
    style.autosize_by_content(
        ws, column=_COL_INDICATOR, header=_HEADERS[2], values=[q.indicator for q in questions], min_width=16, max_width=28,
    )
    ws.column_dimensions[get_column_letter(_COL_QUESTION)].width = 48
    ws.column_dimensions[get_column_letter(_COL_CHOICES)].width = 34
    ws.column_dimensions[get_column_letter(_COL_RESPONSE)].width = 22

    # Row heights follow whichever wrapped column needs the most lines at
    # its now-final width, so long questions/choice lists never get clipped.
    question_width = ws.column_dimensions[get_column_letter(_COL_QUESTION)].width
    choices_width = ws.column_dimensions[get_column_letter(_COL_CHOICES)].width
    for offset, q in enumerate(questions):
        row = _FIRST_DATA_ROW + offset
        height = max(
            style.estimate_wrapped_height(q.text, question_width),
            style.estimate_wrapped_height(_choices_text(q), choices_width),
        )
        ws.row_dimensions[row].height = height

    style.border_range(ws, first_row=_HEADER_ROW, last_row=last_row, first_col=1, last_col=last_col)
    # The grid border pass above is uniform across every column - re-apply
    # the Response column's dashed "fill me in" border on top of it so that
    # cue survives.
    for row in range(_FIRST_DATA_ROW, last_row + 1):
        ws.cell(row=row, column=_COL_RESPONSE).border = _RESPONSE_BORDER

    ws.freeze_panes = f"A{_FIRST_DATA_ROW}"
    ws.auto_filter.ref = f"A{_HEADER_ROW}:{get_column_letter(last_col)}{last_row}"
    style.setup_print(ws, header_row=_HEADER_ROW, last_col=last_col, last_row=last_row)

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
