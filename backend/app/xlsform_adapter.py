"""Converts our IndicatorQuestion objects into the generic XLSForm node
tree that xlsform_export.build_xlsform_workbook() understands, so the same
questions a user picks in the Questionnaire Builder can also be exported
as a KoboToolbox-ready form.

Also turns the builder's per-question logic (skip logic and validation,
see indicator_models.QuestionLogic) into XLSForm `relevant` / `constraint`
expressions."""

import re
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

from .indicator_models import IndicatorQuestion, Language, QuestionLogic, SkipRule, ValidationRule
from .localization import pick, pick_list
from .xlsform_export import (
    XLSFormChoice,
    XLSFormField,
    XLSFormGroup,
    XLSFormValidationError,
    dedupe_name,
    slugify_name,
)

_TYPE_MAP = {
    "single_choice": "select_one",
    "multi_choice": "select_multiple",
    # Our data doesn't distinguish whole numbers from decimals - "integer"
    # covers the vast majority of these questions (age, counts, ...).
    "numeric": "integer",
    "text": "text",
    "date": "date",
    "datetime": "datetime",
    "time": "time",
}

_NUMERIC_OPERATORS = {"=", "!=", ">", ">=", "<", "<="}

# Kobo/Enketo only render a form right-to-left when its label column carries
# a recognised RTL language code (e.g. "label::Arabic (ar)") - a bare,
# unlabelled "label" column (what "en"/"both" forms use) always renders
# left-to-right, even when the text itself is Arabic. So an Arabic-only
# form tags every label/group with the "ar" language explicitly; "en" and
# "both" (mixed-language single column) are unaffected.
def labels_for(text: str, language: Language) -> Dict[str, str]:
    return {"ar": text} if language == "ar" else {}


def kobo_languages(language: Language) -> Optional[List[Tuple[str, str]]]:
    """The `languages` list to hand build_xlsform_workbook(). An Arabic-only
    form still gets one explicit "label::Arabic (ar)" column instead of a
    bare "label" - see labels_for()'s docstring for why that matters. A
    "both" form gets *two* columns, English and Arabic - Kobo/Enketo then
    render their own language switcher (like the screenshot in the chat)
    so the respondent sees one language at a time, not both stacked
    together in the same label."""
    if language == "ar":
        return [("Arabic", "ar")]
    if language == "both":
        return [("English", "en"), ("Arabic", "ar")]
    return None


def bilingual(en: Optional[str], ar: Optional[str], language: Language) -> Tuple[str, Dict[str, str]]:
    """One piece of bilingual text -> (fallback label, per-language labels
    dict), matching whatever kobo_languages(language) declared:
    - "en"/"ar": a single label (falling back to the other side if the
      requested one is blank) and labels_for()'s usual single-language tag.
    - "both": English and Arabic kept *separate* in `labels` (one per
      kobo_languages() column) instead of merged into one string - that's
      what lets Kobo's own dropdown show one language at a time."""
    if language == "both":
        label_en = pick(en, ar, "en") or ""
        label_ar = pick(en, ar, "ar") or ""
        return label_en or label_ar, {"en": label_en, "ar": label_ar}
    label = pick(en, ar, language) or ""
    return label, labels_for(label, language)

# Matches an "Other" choice regardless of which language the choice list
# was localized to before it got here (English "Other (specify)", Arabic
# "أخرى" / the common alternate spelling "اخرى" without the hamza, and
# the bank's other wordings "آخر" / "غير ذلك").
_OTHER_CHOICE_RE = re.compile(r"other|أخرى|اخرى|آخر|غير ذلك", re.IGNORECASE)


def _other_choice_index(options: List[str]) -> Optional[int]:
    for i, option in enumerate(options):
        if _OTHER_CHOICE_RE.search(option):
            return i
    return None


# The bank's own "If other, please specify ..." text questions (English
# "If other nationality, please specify:", Arabic "حدد الجنسية الأخرى:").
# Matched on the raw English/Arabic text, so it works the same whichever
# language the form is exported in.
_OTHER_FOLLOW_UP_EN_RE = re.compile(r"^\s*if other\b", re.IGNORECASE)
_OTHER_FOLLOW_UP_AR_RE = re.compile(r"حدد.*(أخرى|اخرى)")


def _is_other_follow_up(q: IndicatorQuestion) -> bool:
    if q.answer_type in ("single_choice", "multi_choice"):
        return False
    return bool(_OTHER_FOLLOW_UP_EN_RE.search(q.text or "") or _OTHER_FOLLOW_UP_AR_RE.search(q.text_ar or ""))


def _other_relevant(field_name: str, xls_type: str, other_choice: str) -> str:
    ref = f"${{{field_name}}}"
    return f"selected({ref}, '{other_choice}')" if xls_type == "select_multiple" else f"{ref} = '{other_choice}'"


def _number(value: float) -> str:
    """3.0 -> "3", 2.5 -> "2.5" - keeps expressions readable in Kobo."""
    return str(int(value)) if float(value).is_integer() else str(value)


def _string_literal(value: str) -> Optional[str]:
    """XPath has no escape character: quote with whichever quote mark the
    value doesn't contain. None if it contains both."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    return None


def _skip_expression(
    rule: SkipRule,
    parent: IndicatorQuestion,
    parent_name: str,
    parent_choice_names: List[str],
    errors: List[str],
    label: str,
) -> Optional[str]:
    ref = f"${{{parent_name}}}"
    op = rule.operator

    if parent.answer_type in ("single_choice", "multi_choice"):
        try:
            choice = parent_choice_names[int(rule.value)]
        except (ValueError, IndexError):
            errors.append(f"Skip logic on '{label}': the chosen answer no longer exists on the parent question.")
            return None
        if parent.answer_type == "multi_choice":
            if op in ("=", "selected"):
                return f"selected({ref}, '{choice}')"
            if op in ("!=", "not_selected"):
                return f"not(selected({ref}, '{choice}'))"
        elif op in ("=", "!="):
            return f"{ref} {op} '{choice}'"
        errors.append(f"Skip logic on '{label}': operator '{op}' can't be used with a choice question.")
        return None

    if parent.answer_type == "numeric":
        if op not in _NUMERIC_OPERATORS:
            errors.append(f"Skip logic on '{label}': operator '{op}' can't be used with a numeric question.")
            return None
        try:
            number = float(rule.value)
        except ValueError:
            errors.append(f"Skip logic on '{label}': '{rule.value}' is not a number.")
            return None
        return f"{ref} {op} {_number(number)}"

    # free text
    if op not in ("=", "!="):
        errors.append(f"Skip logic on '{label}': a text question can only be compared with 'is' / 'is not'.")
        return None
    literal = _string_literal(rule.value)
    if literal is None:
        errors.append(f"Skip logic on '{label}': the value can't contain both ' and \" quote marks.")
        return None
    return f"{ref} {op} {literal}"


# What min/max measure for each answer type, and the default message the
# enumerator sees when the answer breaks the rule (EN, AR).
_VALIDATION_TARGET = {"numeric": ".", "text": "string-length(.)", "multi_choice": "count-selected(.)"}
_DEFAULT_MESSAGES = {
    "numeric": {
        "both": ("Enter a number between {min} and {max}.", "أدخل رقمًا بين {min} و{max}."),
        "min": ("Enter a number of at least {min}.", "أدخل رقمًا لا يقل عن {min}."),
        "max": ("Enter a number of at most {max}.", "أدخل رقمًا لا يزيد عن {max}."),
    },
    "text": {
        "both": ("The answer must be between {min} and {max} characters.", "يجب أن يكون طول الإجابة بين {min} و{max} حرفًا."),
        "min": ("The answer must be at least {min} characters.", "يجب ألا يقل طول الإجابة عن {min} حرفًا."),
        "max": ("The answer must be at most {max} characters.", "يجب ألا يزيد طول الإجابة عن {max} حرفًا."),
    },
    "multi_choice": {
        "both": ("Select between {min} and {max} options.", "اختر بين {min} و{max} من الخيارات."),
        "min": ("Select at least {min} options.", "اختر {min} خيارات على الأقل."),
        "max": ("Select at most {max} options.", "اختر {max} خيارات كحد أقصى."),
    },
}


def _validation_constraint(
    rule: ValidationRule,
    q: IndicatorQuestion,
    language: Language,
    errors: List[str],
    label: str,
) -> Tuple[Optional[str], str, Dict[str, str]]:
    if rule.min is None and rule.max is None:
        return None, "", {}
    target = _VALIDATION_TARGET.get(q.answer_type)
    if target is None:
        errors.append(f"Validation on '{label}': single-choice questions can't have a validation rule.")
        return None, "", {}
    if rule.min is not None and rule.max is not None and rule.min > rule.max:
        errors.append(f"Validation on '{label}': the minimum ({_number(rule.min)}) is greater than the maximum ({_number(rule.max)}).")
        return None, "", {}

    parts = []
    if rule.min is not None:
        parts.append(f"{target} >= {_number(rule.min)}")
    if rule.max is not None:
        parts.append(f"{target} <= {_number(rule.max)}")
    expression = " and ".join(parts)

    custom = (rule.message or "").strip()
    if custom:
        # Free-typed by the person in one language - shown as-is regardless
        # of which side of a "both" form the respondent picks; better than
        # showing nothing on the other side.
        message, messages = custom, ({"en": custom, "ar": custom} if language == "both" else {})
    else:
        key = "both" if len(parts) == 2 else ("min" if rule.min is not None else "max")
        values = {
            "min": _number(rule.min) if rule.min is not None else "",
            "max": _number(rule.max) if rule.max is not None else "",
        }
        en, ar = (template.format(**values) for template in _DEFAULT_MESSAGES[q.answer_type][key])
        message, messages = bilingual(en, ar, language)
    return expression, message, messages


def _choice_entries(q: IndicatorQuestion, language: Language) -> List[Tuple[str, Dict[str, str]]]:
    """One (fallback label, per-language labels dict) pair per answer
    choice - the same shape bilingual() returns for a single piece of
    text, just one per option. For "both", English and Arabic options are
    matched up by position even if the two lists differ in length (a
    data-entry mismatch, not the normal case, but tolerated rather than
    crashing); otherwise this is exactly pick_list()'s existing single-
    language behaviour, unchanged."""
    if language == "both":
        count = max(len(q.suggested_answers), len(q.suggested_answers_ar))
        entries = []
        for i in range(count):
            en_opt = q.suggested_answers[i] if i < len(q.suggested_answers) else ""
            ar_opt = q.suggested_answers_ar[i] if i < len(q.suggested_answers_ar) else ""
            entries.append(bilingual(en_opt, ar_opt, language))
        return entries
    return [(opt, labels_for(opt, language)) for opt in pick_list(q.suggested_answers, q.suggested_answers_ar, language)]


def questions_to_xlsform_nodes(
    questions: List[IndicatorQuestion],
    group_names: Dict[str, Tuple[str, Optional[str]]],
    logic: Optional[Dict[str, QuestionLogic]] = None,
    language: Language = "en",
) -> List[XLSFormGroup]:
    """Groups the given questions under one begin_group/end_group per
    indicator group, in the order the groups first appear, mirroring the
    Sector > Indicator Group structure the .xlsx export already uses.

    Questions arrive un-localized (their own `text`/`text_ar`,
    `suggested_answers`/`suggested_answers_ar` intact) - this is what picks
    the label(s) for each field, using `language` exactly like
    localize_question() would for "en"/"ar", but for "both" it keeps
    English and Arabic *separate* (see bilingual()) instead of merging
    them into one string, so Kobo's own language switcher can show one at
    a time instead of both stacked together. `group_names` is
    group id -> (name_en, name_ar) for the same reason.

    `logic` (question id -> QuestionLogic) adds skip logic / validation.
    A skip rule may only point at a question that comes *earlier* in the
    form. Every problem found is raised together as XLSFormValidationError."""
    logic = logic or {}
    field_names: Dict[str, int] = {}
    groups: "OrderedDict[str, XLSFormGroup]" = OrderedDict()

    # Pass 1: fix every field's XLSForm name and choice names/labels up
    # front, so skip logic can reference any earlier question by name.
    names: Dict[str, str] = {}
    choice_names: Dict[str, List[str]] = {}
    choice_entries: Dict[str, List[Tuple[str, Dict[str, str]]]] = {}
    for q in questions:
        # Question ids (e.g. "q40") are already unique and valid XLSForm
        # names - dedupe_name is just a safety net, not the normal path.
        names[q.id] = dedupe_name(q.id, field_names)
        if q.answer_type in ("single_choice", "multi_choice"):
            entries = _choice_entries(q, language)
            choice_entries[q.id] = entries
            used: Dict[str, int] = {}  # unique within this one list, not globally
            choice_names[q.id] = [dedupe_name(slugify_name(opt_label, fallback="option"), used) for opt_label, _labels in entries]

    # Position in the *written* form: fields are grouped by indicator group
    # (groups in first-appearance order), which can differ from the
    # selection order - skip logic must point at a field written before it.
    group_order: Dict[str, int] = {}
    for q in questions:
        group_order.setdefault(q.indicator_group_id, len(group_order))
    written = sorted(range(len(questions)), key=lambda i: (group_order[questions[i].indicator_group_id], i))
    position = {questions[i].id: rank for rank, i in enumerate(written)}
    by_id = {q.id: q for q in questions}
    errors: List[str] = []

    def other_choice_of(q: IndicatorQuestion) -> Optional[str]:
        if q.id not in choice_entries:
            return None
        index = _other_choice_index([opt_label for opt_label, _labels in choice_entries[q.id]])
        return None if index is None else choice_names[q.id][index]

    # Link each bank "If other, please specify" question to the nearest
    # choice question with an "Other" answer written before it in the same
    # group, so it only shows once "Other" is picked there.
    other_follow_up: Dict[str, str] = {}  # follow-up id -> parent id
    for rank, i in enumerate(written):
        q = questions[i]
        if not _is_other_follow_up(q):
            continue
        for j in reversed(written[:rank]):
            prev = questions[j]
            if prev.indicator_group_id != q.indicator_group_id:
                break
            if other_choice_of(prev):
                other_follow_up[q.id] = prev.id
                break
    parents_with_follow_up = set(other_follow_up.values())

    def wants_other_specify(question_id: str) -> bool:
        rules = logic.get(question_id)
        return bool(rules and rules.other_specify)

    # Questions another question's skip logic points at have to stay in the
    # form, whatever else would drop them - a `relevant` referencing a field
    # that isn't there is a form Kobo won't accept.
    skip_targets = {rules.skip.question_id for rules in logic.values() if rules and rules.skip}

    # Pass 2: build the groups and fields.
    for q in questions:
        # "Other, please specify" only belongs in the form when the question
        # it hangs off actually asks for it: the per-question "Other needs a
        # specify text box" switch is the single control over that, for the
        # bank's own follow-up question just as much as for the generic box
        # added below. With the switch off, picking "Other" opens nothing.
        parent_id = other_follow_up.get(q.id)
        if parent_id is not None and not wants_other_specify(parent_id) and q.id not in skip_targets:
            continue

        group = groups.get(q.indicator_group_id)
        if group is None:
            group_en, group_ar = group_names.get(q.indicator_group_id, (q.indicator_group_id, None))
            group_label, group_labels = bilingual(group_en, group_ar, language)
            group_name = dedupe_name(slugify_name(group_label, fallback="group"), field_names)
            group = XLSFormGroup(name=group_name, label=group_label, labels=group_labels, children=[])
            groups[q.indicator_group_id] = group

        field_name = names[q.id]
        xls_type = _TYPE_MAP[q.answer_type]
        field_label, field_labels = bilingual(q.text, q.text_ar, language)
        hint_label, hint_labels = bilingual(q.hint, q.hint_ar, language)
        label = field_label.splitlines()[0] if field_label else q.id

        list_name = None
        choices = None
        if xls_type in ("select_one", "select_multiple"):
            list_name = f"{field_name}_choices"
            choices = [
                XLSFormChoice(name=name, label=opt_label, labels=opt_labels)
                for name, (opt_label, opt_labels) in zip(choice_names[q.id], choice_entries[q.id])
            ]

        relevant = constraint = None
        constraint_message, constraint_messages = "", {}
        rules = logic.get(q.id)
        if rules and rules.skip:
            parent = by_id.get(rules.skip.question_id)
            if parent is None:
                errors.append(f"Skip logic on '{label}' depends on a question that isn't in the questionnaire.")
            elif position[parent.id] >= position[q.id]:
                errors.append(f"Skip logic on '{label}' depends on a question that comes after it in the form.")
            else:
                relevant = _skip_expression(
                    rules.skip, parent, names[parent.id], choice_names.get(parent.id, []), errors, label
                )
        elif q.id in other_follow_up:
            # No skip rule set by hand - show only when "Other" is picked.
            parent = by_id[other_follow_up[q.id]]
            relevant = _other_relevant(names[parent.id], _TYPE_MAP[parent.answer_type], other_choice_of(parent))
        validation = rules.validation if rules and rules.validation else None
        if validation is None and (q.range_min is not None or q.range_max is not None):
            # A range the uploaded file itself gave (a "Rating /10" column) - unless the person set their own.
            validation = ValidationRule(min=q.range_min, max=q.range_max)
        if validation:
            constraint, constraint_message, constraint_messages = _validation_constraint(
                validation, q, language, errors, label
            )

        group.children.append(
            XLSFormField(
                type=xls_type,
                name=field_name,
                label=field_label,
                labels=field_labels,
                required=q.required,
                relevant=relevant,
                hint=hint_label or None,
                hints=hint_labels,
                constraint=constraint,
                constraint_message=constraint_message or None,
                constraint_messages=constraint_messages,
                list_name=list_name,
                choices=choices,
                appearance=q.appearance,
                default=q.default,
            )
        )

        # The bank's own "If other, please specify" question already follows
        # this one - don't add a second, generic specify box.
        if wants_other_specify(q.id) and q.id not in parents_with_follow_up:
            other_choice = other_choice_of(q)
            if other_choice is None:
                errors.append(f"'Other, please specify' on '{label}' needs an 'Other' answer choice, but none was found.")
            else:
                specify_relevant = _other_relevant(field_name, xls_type, other_choice)
                specify_label, specify_labels = bilingual("Please specify", "يرجى التحديد", language)
                group.children.append(
                    XLSFormField(
                        type="text",
                        name=dedupe_name(f"{field_name}_other_text", field_names),
                        label=specify_label,
                        labels=specify_labels,
                        required=True,
                        relevant=specify_relevant,
                    )
                )

    if errors:
        raise XLSFormValidationError(errors)
    return list(groups.values())


# Every XLSForm export opens with a "Full name" question so a data collector
# always records who answered - but the bank already carries name questions
# ("Full name", "Beneficiary code / name"), and uploaded questionnaires
# usually ask for one too. When the form already asks, the prepended field is
# dropped rather than asking the same thing twice.
#
# A match needs a name word *and* something tying that name to the person
# answering: "Project name", "Enumerator name" and "Shelter name / location"
# all name someone or something else, so those keep their own name field.
_NAME_WORD_RE = re.compile(r"\bnames?\b|اسم", re.IGNORECASE)

_NAME_OWNER_RE = re.compile(
    r"\b(?:full|first|last|family|given|sur)\s*names?\b"
    r"|\byour\s+(?:full\s+)?names?\b"
    r"|\b(?:respondent|beneficiary|participant|applicant|candidate|interviewee|client)s?\b"
    r"|\b(?:household\s+head|head\s+of\s+(?:the\s+)?household)\b"
    r"|الاسم\s*(?:الكامل|الثلاثي|الرباعي)"
    r"|اسمك"
    r"|المستفيد|مستفيدة|المشارك|المشاركة|المستجيب|المجيب|المرشح|المرشحة",
    re.IGNORECASE,
)

# A question labelled just "Name" / "الاسم" is asking for the respondent's.
_BARE_NAME_RE = re.compile(r"^\s*(?:full\s+)?names?\s*[:?]?\s*$|^\s*الاسم\s*[:؟]?\s*$", re.IGNORECASE)


def asks_for_respondent_name(text: Optional[str]) -> bool:
    """Whether a question label is already asking who the respondent is."""
    text = (text or "").strip()
    if not text:
        return False
    if _BARE_NAME_RE.match(text):
        return True
    return bool(_NAME_WORD_RE.search(text) and _NAME_OWNER_RE.search(text))


def _node_asks_for_respondent_name(node: object) -> bool:
    """Groups are searched through rather than matched on: it's the questions
    inside them that ask for a name, not the group heading."""
    children = getattr(node, "children", None)
    if children is not None:
        return any(_node_asks_for_respondent_name(child) for child in children)
    labels = [getattr(node, "label", "")] + list(getattr(node, "labels", {}).values())
    return any(asks_for_respondent_name(label) for label in labels)


def respondent_name_field(language: Language) -> XLSFormField:
    """The "Full name" question every XLSForm export opens with."""
    label, labels = bilingual("Full name", "الاسم الكامل", language)
    return XLSFormField(type="text", name="respondent_name", label=label, labels=labels, required=True)


def with_respondent_name(nodes: List[object], language: Language) -> List[object]:
    """`nodes` with the respondent-name question in front - unless they
    already ask for it, in which case they're returned untouched."""
    if any(_node_asks_for_respondent_name(node) for node in nodes):
        return list(nodes)
    return [respondent_name_field(language), *nodes]
