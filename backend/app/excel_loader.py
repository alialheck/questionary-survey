"""
Loads Groups & Questions straight out of the reference workbook
"Annex 1_ Beneficiary Selection Form Template xlsx.xlsx".

Each of the three "Beneficiary Selection - ..." sheets becomes one Group.
Rows in a sheet are, in order: a section title, then one or more question
rows (QUESTION | CHOICES | SCORE | MAXIMUM SCORE), until the next section
title or the closing "TOTAL SCORE" row.

The SCORE cell is free text written by hand in the workbook, e.g.:
    "No, no difficulty (0)\\nYes, some difficulty (1) \\n..."
    "Elderly people =1\\n Disabled people =1\\n..."
    "51-75% / 75-100% =2\\n <25% / 25-50% =1\\n0% =0"
so parsing tries a "(N)" pattern then a "=N" pattern per line, and a line
that groups several labels with "/" is expanded into one option per label,
all sharing that line's point value.
"""

import re
from functools import lru_cache
from typing import Dict, List, Optional

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet

from .config import EXCEL_FILE_PATH
from .models import GroupDetail, Question, ScoreOption, VulnerabilityBand

# Section title rows are plain labels (no choices/score/max) that group the
# questions below them. Matched case-insensitively against the QUESTION cell.
SECTION_TITLES = {
    "basic personal information",
    "socio-economic information",
    "protection",
    "tvet",
    "agriculture",
}

# Questions that are a checklist of independent flags (pick any that apply,
# points are summed) rather than a single ordinal scale. Identified from the
# actual wording used in the workbook.
MULTI_SELECT_QUESTIONS = {
    "do you have any of the following in your household?",
}

GROUP_DEFS = [
    {
        "id": "basic",
        "sheet": "Beneficiary Selection - Basic F",
        "name": "Basic Beneficiary Form",
        "description": "General screening form used to assess baseline vulnerability for standard assistance.",
    },
    {
        "id": "tvet",
        "sheet": "Beneficiary Selection - TVET",
        "name": "TVET Beneficiary Form",
        "description": "Selection form for candidates applying to Technical and Vocational Education and Training (TVET) programs.",
    },
    {
        "id": "farmers",
        "sheet": "Beneficiary Selection - Farmers",
        "name": "Farmers Beneficiary Form",
        "description": "Selection form for beneficiaries engaged in agricultural livelihoods.",
    },
]

_SCORE_LINE_PAREN = re.compile(r"^(.*?)\s*\(\s*(-?\d+(?:\.\d+)?)\s*\)\s*$")
_SCORE_LINE_EQUALS = re.compile(r"^(.*?)\s*=\s*(-?\d+(?:\.\d+)?)\s*$")
_RANGE_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)")


def _clean(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).replace("\r", "\n").strip()
    return text or None


def _parse_score_cell(raw: Optional[str]) -> List[ScoreOption]:
    """Turn a free-text SCORE cell into a list of (label, points) options."""
    if not raw:
        return []
    options: List[ScoreOption] = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        match = _SCORE_LINE_PAREN.match(line) or _SCORE_LINE_EQUALS.match(line)
        if match:
            label_part, points_str = match.groups()
            points = float(points_str)
            labels = [p.strip() for p in label_part.split("/") if p.strip()]
            if not labels:
                continue
            for label in labels:
                options.append(ScoreOption(label=label, points=points))
        else:
            # A line with no point value (e.g. "Don't know") - still a valid
            # option to pick, it just never contributes to the score.
            options.append(ScoreOption(label=line, points=None))
    return options


def _parse_choice_cell(raw: Optional[str]) -> List[str]:
    """Fallback option list for unscored questions, from the CHOICES cell."""
    if not raw:
        return []
    text = raw.strip()
    if "\n" in text:
        parts = text.split("\n")
    elif "/" in text:
        parts = text.split("/")
    else:
        parts = [text]
    return [p.strip().lstrip("☐").strip() for p in parts if p.strip()]


def _infer_type(question_text: str, choices_raw: Optional[str], score_options: List[ScoreOption]) -> str:
    if score_options:
        key = question_text.strip().lower()
        return "multi_select_scored" if key in MULTI_SELECT_QUESTIONS else "single_choice_scored"
    choices_lc = (choices_raw or "").strip().lower()
    if "numeric" in choices_lc:
        return "numeric"
    if choices_lc in ("", "text"):
        return "text"
    return "single_choice"


def _parse_vulnerability_bands(ws: Worksheet) -> List[VulnerabilityBand]:
    """Reads the small LOW/MEDIUM/HIGH score-range table some sheets have
    off to the side (only TVET and Farmers define one in this workbook)."""
    header_cell = None
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value.strip().upper() == "VULNERABILITY SCORE":
                header_cell = cell
                break
        if header_cell:
            break
    if header_cell is None:
        return []

    labels_row = header_cell.row + 1
    ranges_row = header_cell.row + 2
    col = header_cell.column

    bands: List[VulnerabilityBand] = []
    for offset in range(3):
        label = ws.cell(labels_row, col + offset).value
        rng = ws.cell(ranges_row, col + offset).value
        if not label or not rng:
            continue
        match = _RANGE_RE.search(str(rng))
        if not match:
            continue
        bands.append(
            VulnerabilityBand(
                label=str(label).strip(),
                min_score=float(match.group(1)),
                max_score=float(match.group(2)),
            )
        )
    return bands


def _fallback_bands(max_score: float) -> List[VulnerabilityBand]:
    """Equal-thirds bands for the one sheet (Basic Form) that doesn't
    define its own LOW/MEDIUM/HIGH table in the workbook."""
    third = max_score / 3
    return [
        VulnerabilityBand(label="LOW", min_score=0, max_score=round(third, 1)),
        VulnerabilityBand(label="MEDIUM", min_score=round(third, 1), max_score=round(third * 2, 1)),
        VulnerabilityBand(label="HIGH", min_score=round(third * 2, 1), max_score=round(max_score, 1)),
    ]


def _load_group(wb, group_def: dict) -> GroupDetail:
    ws = wb[group_def["sheet"]]

    sections: List[str] = []
    questions: List[Question] = []
    current_section = "General"
    declared_total: Optional[float] = None
    question_n = 0

    for row in ws.iter_rows(min_row=2, values_only=True):
        question_cell = row[0] if len(row) > 0 else None
        choices_cell = row[1] if len(row) > 1 else None
        score_cell = row[2] if len(row) > 2 else None
        max_cell = row[3] if len(row) > 3 else None

        question_text = _clean(question_cell)
        if not question_text:
            continue

        key = question_text.strip().lower()
        if key == "total score":
            declared_total = float(max_cell) if isinstance(max_cell, (int, float)) else None
            break

        choices_raw = _clean(choices_cell)
        score_raw = _clean(score_cell)
        max_score_val = float(max_cell) if isinstance(max_cell, (int, float)) else 0.0

        is_section_title = key in SECTION_TITLES and not choices_raw and not score_raw and max_cell is None
        if is_section_title:
            current_section = question_text
            if current_section not in sections:
                sections.append(current_section)
            continue

        if current_section not in sections:
            sections.append(current_section)

        score_options = _parse_score_cell(score_raw)
        q_type = _infer_type(question_text, choices_raw, score_options)

        if score_options:
            options = score_options
        elif q_type in ("numeric", "text"):
            # free-form input: raw_choices already carries the hint (e.g. "Numeric (years)")
            options = []
        else:
            options = [ScoreOption(label=c, points=None) for c in _parse_choice_cell(choices_raw)]

        question_n += 1
        questions.append(
            Question(
                id=f"{group_def['id']}-q{question_n}",
                section=current_section,
                text=question_text,
                type=q_type,
                options=options,
                max_score=max_score_val,
                raw_choices=choices_raw,
            )
        )

    computed_max = round(sum(q.max_score for q in questions), 2)
    scored_count = sum(1 for q in questions if q.max_score > 0)

    file_bands = _parse_vulnerability_bands(ws)
    bands = file_bands if file_bands else _fallback_bands(computed_max)

    return GroupDetail(
        id=group_def["id"],
        name=group_def["name"],
        description=group_def["description"],
        source_sheet=group_def["sheet"],
        question_count=len(questions),
        scored_question_count=scored_count,
        max_score=computed_max,
        sections=sections,
        questions=questions,
        vulnerability_bands=bands,
        declared_total_score=declared_total,
        bands_source="file" if file_bands else "computed",
    )


@lru_cache(maxsize=1)
def _load_all() -> Dict[str, GroupDetail]:
    if not EXCEL_FILE_PATH.exists():
        raise FileNotFoundError(
            f"Reference workbook not found at '{EXCEL_FILE_PATH}'. "
            "Set the EXCEL_FILE_PATH environment variable or place the file there."
        )
    wb = openpyxl.load_workbook(EXCEL_FILE_PATH, data_only=True)
    return {gdef["id"]: _load_group(wb, gdef) for gdef in GROUP_DEFS}


def get_groups() -> List[GroupDetail]:
    return list(_load_all().values())


def get_group(group_id: str) -> Optional[GroupDetail]:
    return _load_all().get(group_id)


def reload_groups() -> Dict[str, GroupDetail]:
    """Clears the cache and re-reads the workbook from disk."""
    _load_all.cache_clear()
    return _load_all()
