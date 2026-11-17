from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

# date / datetime / time come from uploaded files (e.g. a "Date/time of
# interview:" cell in a Word form) - the question bank itself never uses them.
AnswerType = Literal["single_choice", "multi_choice", "numeric", "text", "date", "datetime", "time"]

# The builder's language toggle: show English, Arabic, or both. "both"
# is also what a caller sends to /api/questionnaire/generate* to bake
# both languages into the exported file.
Language = Literal["en", "ar", "both"]


class IndicatorQuestion(BaseModel):
    id: str
    sector_id: str
    indicator_group_id: str
    indicator: str
    indicator_ar: Optional[str] = None
    text: str
    text_ar: Optional[str] = None
    answer_type: AnswerType
    suggested_answers: List[str] = Field(default_factory=list)
    suggested_answers_ar: List[str] = Field(default_factory=list)
    hint: Optional[str] = None  # original "Suggested Answer" text, shown for numeric/text questions
    hint_ar: Optional[str] = None
    notes: Optional[str] = None
    # Set by uploaded Word forms (pre_post_export's table reader), not the bank:
    default: Optional[str] = None  # pre-filled answer, e.g. "trainer" from "Job role: trainer"
    appearance: Optional[str] = None  # XLSForm appearance, e.g. "likert" (rating scale), "multiline"
    required: bool = True
    range_min: Optional[float] = None  # a "Rating /10" column -> 0..10, checked like a validation rule
    range_max: Optional[float] = None


class IndicatorGroupSummary(BaseModel):
    id: str
    sector_id: str
    name: str
    name_ar: Optional[str] = None
    question_count: int


class SectorSummary(BaseModel):
    id: str
    name: str
    name_ar: Optional[str] = None
    indicator_group_count: int
    question_count: int


class IndicatorSummary(BaseModel):
    id: str
    indicator_group_id: str
    name: str
    question_count: int


# "=" / "!=" work for every answer type; the ordering operators only make
# sense for numeric questions; "selected" / "not_selected" are for
# multi-choice questions (XLSForm's selected() function).
SkipOperator = Literal["=", "!=", ">", ">=", "<", "<=", "selected", "not_selected"]


class SkipRule(BaseModel):
    """Skip logic (XLSForm `relevant`): show this question only when an
    earlier question's answer matches."""

    question_id: str
    operator: SkipOperator = "="
    # For choice questions: the option's index in suggested_answers (as a
    # string), so it survives the EN/AR label switch. Otherwise the raw
    # number/text to compare against.
    value: str


class ValidationRule(BaseModel):
    """Validation (XLSForm `constraint`) on this question's own answer.
    min/max mean the value for numeric questions, the character count for
    text questions, and the number of ticked options for multi-choice."""

    min: Optional[float] = None
    max: Optional[float] = None
    message: Optional[str] = None  # shown to the enumerator; a default is generated if empty


class QuestionLogic(BaseModel):
    skip: Optional[SkipRule] = None
    validation: Optional[ValidationRule] = None
    # When true, and this is a single/multi-choice question with an "Other"
    # option, the export adds a required text field right after it that
    # only shows up once the respondent picks "Other".
    other_specify: bool = False


class QuestionnaireRequest(BaseModel):
    question_ids: List[str] = Field(default_factory=list)
    language: Language = "en"
    logic: Dict[str, QuestionLogic] = Field(default_factory=dict)  # question id -> its logic
