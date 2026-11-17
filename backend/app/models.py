from typing import List, Literal, Optional, Union

from pydantic import BaseModel, Field

QuestionType = Literal[
    "single_choice_scored",  # pick one option, each option carries points
    "multi_select_scored",   # pick any number of options, points are summed
    "single_choice",         # pick one option, informational only (no scoring)
    "numeric",                # free numeric entry, informational only
    "text",                   # free text entry, informational only
]


class ScoreOption(BaseModel):
    """One selectable answer for a question, with its scoring value if any."""

    label: str
    points: Optional[float] = None  # None => this option is not scored


class Question(BaseModel):
    id: str
    section: str
    text: str
    type: QuestionType
    options: List[ScoreOption] = Field(default_factory=list)
    max_score: float = 0
    raw_choices: Optional[str] = None  # original "CHOICES" cell, kept for reference/display


class VulnerabilityBand(BaseModel):
    label: str  # e.g. LOW / MEDIUM / HIGH
    min_score: float
    max_score: float


class GroupSummary(BaseModel):
    id: str
    name: str
    description: str
    source_sheet: str
    question_count: int
    scored_question_count: int
    max_score: float


class GroupDetail(GroupSummary):
    sections: List[str]
    questions: List[Question]
    vulnerability_bands: List[VulnerabilityBand]
    declared_total_score: Optional[float] = None
    bands_source: Literal["file", "computed"] = "file"


class AnswerIn(BaseModel):
    question_id: str
    # a single choice label, a list of labels (multi-select), or a raw numeric/text value
    value: Union[str, List[str], float, None] = None


class AssessmentSubmission(BaseModel):
    beneficiary_name: Optional[str] = None
    answers: List[AnswerIn] = Field(default_factory=list)
    notes: Optional[str] = None


class SectionScore(BaseModel):
    section: str
    score: float
    max_score: float


class AssessmentResult(BaseModel):
    group_id: str
    beneficiary_name: Optional[str] = None
    total_score: float
    max_score: float
    percentage: float
    vulnerability_level: Optional[str] = None
    band: Optional[VulnerabilityBand] = None
    section_breakdown: List[SectionScore]
    unanswered_scored_questions: List[str] = Field(default_factory=list)
    notes: Optional[str] = None
