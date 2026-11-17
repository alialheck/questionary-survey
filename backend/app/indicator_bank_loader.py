"""Builds the Sector -> Indicator Group -> Question hierarchy served by the
questionnaire builder, from the SQLite mirror of the Question Bank workbook
(see question_bank_db.py for how the workbook gets into SQLite).

The bank's own "Section" column (e.g. "Basic Personal Information",
"Household Composition", ...) is used as both the sector and the single
indicator group under it - the bank doesn't have a finer grouping level, so
each sector has exactly one indicator group, named the same as the sector.
A "Note / ملاحظة" row (an instructional blurb, not a real question - e.g.
"Instructions: choose the most appropriate answer...") is stored in the
database like any other row but skipped here, since it has no answer type
a respondent could actually fill in.
"""

import re
from typing import Dict, List, Optional, Tuple

from . import question_bank_db
from .indicator_models import IndicatorGroupSummary, IndicatorQuestion, IndicatorSummary, SectorSummary

# Indicators whose questions allow more than one answer even when the
# workbook's own "Type" cell doesn't say "Select multiple" for them.
MULTI_SELECT_INDICATORS = {
    "language skills",
}

_ANSWER_TYPE_MAP = {
    "select one": "single_choice",
    "select multiple": "multi_choice",
    "number": "numeric",
    "text": "text",
    "date": "text",  # no dedicated date type in the model; closest fit
}


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "item"


def _answer_type(qtype: Optional[str], indicator: Optional[str]) -> Optional[str]:
    """Maps a raw "Type / النوع" cell (e.g. "Select one / اختيار واحد") to
    an AnswerType, or None when the row is a "Note" - not an answerable
    question at all."""
    key = (qtype or "").split("/")[0].strip().lower()
    if key == "note":
        return None
    if (indicator or "").strip().lower() in MULTI_SELECT_INDICATORS:
        return "multi_choice"
    return _ANSWER_TYPE_MAP.get(key, "text")


def _parse_options(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    text = raw.strip()
    parts = text.split("\n") if "\n" in text else text.split("/")
    return [p.strip() for p in parts if p.strip()]


def _build_from_rows(
    rows,
) -> Tuple[Dict[str, SectorSummary], Dict[str, IndicatorGroupSummary], List[IndicatorQuestion]]:
    sectors: Dict[str, SectorSummary] = {}
    sector_order: List[str] = []
    groups: Dict[str, IndicatorGroupSummary] = {}
    group_order: List[str] = []
    questions: List[IndicatorQuestion] = []

    sector_group_ids: Dict[str, set] = {}
    sector_question_counts: Dict[str, int] = {}
    group_question_counts: Dict[str, int] = {}

    for row in rows:
        section = row["section_en"] or "General"
        sector_id = _slugify(section)
        group_id = f"{sector_id}__main"

        section_ar = row["section_ar"]

        if sector_id not in sectors:
            sectors[sector_id] = SectorSummary(
                id=sector_id, name=section, name_ar=section_ar, indicator_group_count=0, question_count=0
            )
            sector_order.append(sector_id)
            sector_group_ids[sector_id] = set()
            sector_question_counts[sector_id] = 0

        if group_id not in groups:
            groups[group_id] = IndicatorGroupSummary(
                id=group_id, sector_id=sector_id, name=section, name_ar=section_ar, question_count=0
            )
            group_order.append(group_id)
            group_question_counts[group_id] = 0
            sector_group_ids[sector_id].add(group_id)

        answer_type = _answer_type(row["qtype"], section)
        if answer_type is None:
            continue

        options_en = _parse_options(row["options_en"])
        options_ar = _parse_options(row["options_ar"])
        is_choice = answer_type in ("single_choice", "multi_choice")
        is_free_form = answer_type in ("numeric", "text")
        questions.append(
            IndicatorQuestion(
                id=f"q{row['num']}",
                sector_id=sector_id,
                indicator_group_id=group_id,
                indicator=section,
                indicator_ar=section_ar,
                text=row["question_en"],
                text_ar=row["question_ar"],
                answer_type=answer_type,
                suggested_answers=options_en if is_choice else [],
                suggested_answers_ar=options_ar if is_choice else [],
                hint=row["options_en"] if is_free_form else None,
                hint_ar=row["options_ar"] if is_free_form else None,
                notes=row["notes"],
            )
        )
        sector_question_counts[sector_id] += 1
        group_question_counts[group_id] += 1

    for sid, summary in sectors.items():
        summary.question_count = sector_question_counts.get(sid, 0)
        summary.indicator_group_count = len(sector_group_ids.get(sid, ()))
    for gid, summary in groups.items():
        summary.question_count = group_question_counts.get(gid, 0)

    return (
        {sid: sectors[sid] for sid in sector_order},
        {gid: groups[gid] for gid in group_order},
        questions,
    )


def _load_all():
    """Picks up any edit to the workbook (including brand new rows) before
    every read, then builds the in-memory hierarchy from SQLite - the sync
    check is a cheap file stat, so this stays fast when nothing changed."""
    question_bank_db.sync_if_changed()
    return _build_from_rows(question_bank_db.fetch_all())


def get_sectors() -> List[SectorSummary]:
    sectors, _groups, _questions = _load_all()
    return list(sectors.values())


def get_sector(sector_id: str) -> Optional[SectorSummary]:
    sectors, _groups, _questions = _load_all()
    return sectors.get(sector_id)


def get_indicator_groups(sector_id: str) -> List[IndicatorGroupSummary]:
    _sectors, groups, _questions = _load_all()
    return [g for g in groups.values() if g.sector_id == sector_id]


def get_indicator_group(group_id: str) -> Optional[IndicatorGroupSummary]:
    _sectors, groups, _questions = _load_all()
    return groups.get(group_id)


def get_questions(group_id: str) -> List[IndicatorQuestion]:
    _sectors, _groups, questions = _load_all()
    return [q for q in questions if q.indicator_group_id == group_id]


def get_indicators(group_id: str) -> List[IndicatorSummary]:
    """Distinct indicators within one indicator group, in sheet order."""
    order: List[str] = []
    counts: Dict[str, int] = {}
    for q in get_questions(group_id):
        name = q.indicator or "General"
        if name not in counts:
            counts[name] = 0
            order.append(name)
        counts[name] += 1
    return [
        IndicatorSummary(
            id=f"{group_id}::{_slugify(name)}",
            indicator_group_id=group_id,
            name=name,
            question_count=counts[name],
        )
        for name in order
    ]


def get_indicator(indicator_id: str) -> Optional[IndicatorSummary]:
    if "::" not in indicator_id:
        return None
    group_id, _, _ = indicator_id.partition("::")
    return next((ind for ind in get_indicators(group_id) if ind.id == indicator_id), None)


def get_questions_by_indicator(indicator_id: str) -> List[IndicatorQuestion]:
    """The questions for one indicator (as returned by get_indicators)."""
    if "::" not in indicator_id:
        return []
    group_id, _, _ = indicator_id.partition("::")
    return [
        q for q in get_questions(group_id) if f"{group_id}::{_slugify(q.indicator or 'General')}" == indicator_id
    ]


def get_all_questions() -> List[IndicatorQuestion]:
    _sectors, _groups, questions = _load_all()
    return questions


def get_questions_by_ids(question_ids: List[str]) -> List[IndicatorQuestion]:
    """Returns the matching questions in the order the caller asked for, so the
    order set in the builder's questionnaire preview is what lands in the export.
    Unknown ids are skipped; duplicates are returned once."""
    by_id = {q.id: q for q in get_all_questions()}
    seen = set()
    ordered: List[IndicatorQuestion] = []
    for qid in question_ids:
        question = by_id.get(qid)
        if question is not None and qid not in seen:
            seen.add(qid)
            ordered.append(question)
    return ordered


def reload_indicator_bank():
    """Forces a re-sync from the workbook (regardless of whether it looks
    changed) and rebuilds the hierarchy - used by the admin /reload endpoint."""
    question_bank_db.sync_from_excel()
    return _build_from_rows(question_bank_db.fetch_all())
