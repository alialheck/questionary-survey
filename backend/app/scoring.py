from typing import Dict, List, Optional

from .models import AssessmentResult, AssessmentSubmission, GroupDetail, SectionScore, VulnerabilityBand


def _find_band(bands: List[VulnerabilityBand], score: float) -> Optional[VulnerabilityBand]:
    for band in bands:
        if band.min_score <= score <= band.max_score:
            return band
    if not bands:
        return None
    # outside every declared range: clamp to the nearest edge band
    return bands[-1] if score > bands[-1].max_score else bands[0]


def compute_assessment(group: GroupDetail, submission: AssessmentSubmission) -> AssessmentResult:
    answers_by_id: Dict[str, object] = {a.question_id: a.value for a in submission.answers}

    section_totals: Dict[str, float] = {s: 0.0 for s in group.sections}
    section_max: Dict[str, float] = {s: 0.0 for s in group.sections}
    for q in group.questions:
        section_max[q.section] = section_max.get(q.section, 0.0) + q.max_score

    total_score = 0.0
    unanswered: List[str] = []

    for q in group.questions:
        if q.max_score <= 0:
            continue  # informational / unscored question, doesn't affect the score

        value = answers_by_id.get(q.id)
        if value is None:
            unanswered.append(q.id)
            continue

        points_map = {opt.label: (opt.points or 0.0) for opt in q.options}

        if q.type == "multi_select_scored":
            selected = value if isinstance(value, list) else [value]
            gained = sum(points_map.get(str(v), 0.0) for v in selected)
        else:
            gained = points_map.get(str(value), 0.0)

        total_score += gained
        section_totals[q.section] = section_totals.get(q.section, 0.0) + gained

    max_score = group.max_score
    percentage = round((total_score / max_score) * 100, 1) if max_score else 0.0
    band = _find_band(group.vulnerability_bands, total_score)

    breakdown = [
        SectionScore(
            section=s,
            score=round(section_totals.get(s, 0.0), 2),
            max_score=round(section_max.get(s, 0.0), 2),
        )
        for s in group.sections
    ]

    return AssessmentResult(
        group_id=group.id,
        beneficiary_name=submission.beneficiary_name,
        total_score=round(total_score, 2),
        max_score=max_score,
        percentage=percentage,
        vulnerability_level=band.label if band else None,
        band=band,
        section_breakdown=breakdown,
        unanswered_scored_questions=unanswered,
        notes=submission.notes,
    )
