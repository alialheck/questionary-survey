"""Builds a downloadable .pdf questionnaire from a chosen set of questions,
grouped the same way as the Excel/Word exports: one heading per sector, one
sub-heading per indicator group, each question with its suggested answer
choices and a blank response line underneath.

Uses fpdf2's built-in core fonts (Latin-1 only, no bundled TTF needed, so
this stays dependency-free and portable) - _latin1_safe() below swaps the
common "smart" punctuation the source workbook uses (curly quotes, en/em
dashes, ellipses) for plain ASCII first, then falls back to replacing any
still-unsupported character rather than ever failing to generate the file.
"""

from typing import Dict, List

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from .indicator_models import IndicatorQuestion

_BRAND_BLUE = (0, 72, 131)
_MUTED_GRAY = (100, 116, 139)

_PUNCTUATION_MAP = {
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "–": "-",
    "—": "-",
    "…": "...",
    " ": " ",
    "●": "-",  # ●
    "•": "-",  # •
}


def _latin1_safe(text: str) -> str:
    for src, dst in _PUNCTUATION_MAP.items():
        text = text.replace(src, dst)
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _choices_text(q: IndicatorQuestion) -> str:
    if q.hint:
        return f"({q.hint})"
    return ""


class _QuestionnairePDF(FPDF):
    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(*_MUTED_GRAY)
        self.cell(0, 10, f"Page {self.page_no()}", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _line(pdf: FPDF, height: float, text: str) -> None:
    """multi_cell that always wraps back to the left margin afterward - the
    default (new_x=XPos.RIGHT) leaves the cursor pinned at the right margin,
    which breaks every call after the second one on a line."""
    pdf.multi_cell(0, height, _latin1_safe(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def build_pdf(
    questions: List[IndicatorQuestion],
    sector_names: Dict[str, str],
    group_names: Dict[str, str],
    title: str = "Questionnaire",
) -> bytes:
    pdf = _QuestionnairePDF()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(18, 16, 18)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(*_BRAND_BLUE)
    _line(pdf, 10, title)
    pdf.ln(2)

    prev_sector_id = None
    prev_group_id = None
    question_number = 0

    for q in questions:
        if q.sector_id != prev_sector_id:
            pdf.ln(2)
            pdf.set_font("Helvetica", "B", 14)
            pdf.set_text_color(*_BRAND_BLUE)
            _line(pdf, 8, sector_names.get(q.sector_id, q.sector_id))
            prev_group_id = None
        if q.indicator_group_id != prev_group_id:
            pdf.set_font("Helvetica", "B", 12)
            pdf.set_text_color(30, 41, 59)
            _line(pdf, 7, group_names.get(q.indicator_group_id, q.indicator_group_id))

        prev_sector_id = q.sector_id
        prev_group_id = q.indicator_group_id
        question_number += 1

        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(15, 23, 42)
        _line(pdf, 6, f"{question_number}. {q.text}")

        if q.answer_type in ("single_choice", "multi_choice"):
            pdf.set_font("Helvetica", "", 10)
            pdf.set_text_color(51, 65, 85)
            for choice in q.suggested_answers:
                _line(pdf, 6, f"  - {choice}")
        else:
            hint = _choices_text(q)
            if hint:
                pdf.set_font("Helvetica", "I", 10)
                pdf.set_text_color(*_MUTED_GRAY)
                _line(pdf, 6, f"Expected answer: {hint}")

        pdf.set_font("Helvetica", "", 10)
        pdf.set_text_color(*_MUTED_GRAY)
        _line(pdf, 6, "Response: " + "_" * 45)
        pdf.ln(3)

    if not questions:
        pdf.set_font("Helvetica", "", 11)
        pdf.set_text_color(15, 23, 42)
        _line(pdf, 8, "No questions were selected.")

    return bytes(pdf.output())
