"""Builds a KoboToolbox-importable XLSForm (.xlsx) - see https://xlsform.org.

This module is a generic, standalone XLSForm builder (it doesn't know
anything about the indicator bank): callers hand it a tree of fields,
groups and repeats, and it produces the standard three-sheet workbook
("survey", "choices", "settings") that KoboToolbox and other ODK-family
tools import directly. `indicator_bank_adapter.py` is the piece that
converts *our* IndicatorQuestion objects into that generic tree.

Every write is validated first (see _validate): duplicate names, an
unknown/invalid type, a select_one/select_multiple whose list_name has
no matching rows in "choices", or a choice name with spaces all raise
XLSFormValidationError with every problem found, rather than silently
writing a broken form.

prune_cascade_columns() / choice_list_errors() are shared with
kobo_form_export, which re-exports existing Kobo forms that can carry
cascading choice lists (this builder itself never writes a choice_filter).
"""

import re
from dataclasses import dataclass, field
from io import BytesIO
from typing import Dict, Iterable, List, Optional, Set, Tuple, Union

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

# XLSForm type keywords this builder accepts. select_one/select_multiple are
# written as "select_one <list_name>" / "select_multiple <list_name>" - the
# list name is supplied separately (XLSFormField.list_name), not typed here.
FIELD_TYPES = {
    "text",
    "integer",
    "decimal",
    "date",
    "datetime",
    "time",
    "select_one",
    "select_multiple",
    "geopoint",
    "image",
    "note",
    "calculate",
}

_HEADER_FONT = Font(bold=True)


def slugify_name(label: str, fallback: str = "field") -> str:
    """Converts a free-text label into a valid, snake_case XLSForm name:
    starts with a letter, only letters/numbers/underscores. Used to derive
    `name` from `label` when the caller doesn't already have a stable id."""
    text = re.sub(r"[^A-Za-z0-9]+", "_", label.strip()).strip("_").lower()
    if not text or not text[0].isalpha():
        text = f"{fallback}_{text}".strip("_")
    return text or fallback


def dedupe_name(name: str, used: Dict[str, int]) -> str:
    """Returns `name`, or `name_2`, `name_3`, ... if it was already used.
    `used` is a caller-owned counter dict, reused across every name in the
    same form so the whole survey/choices sheet stays unique."""
    count = used.get(name, 0) + 1
    used[name] = count
    return name if count == 1 else f"{name}_{count}"


# ============================== DATA MODEL ==============================


@dataclass
class XLSFormChoice:
    name: str
    label: str
    labels: Dict[str, str] = field(default_factory=dict)  # language code -> label


@dataclass
class XLSFormField:
    type: str
    name: str
    label: str
    labels: Dict[str, str] = field(default_factory=dict)  # language code -> label
    required: bool = False
    relevant: Optional[str] = None
    hint: Optional[str] = None
    hints: Dict[str, str] = field(default_factory=dict)  # language code -> hint
    constraint: Optional[str] = None
    constraint_message: Optional[str] = None
    constraint_messages: Dict[str, str] = field(default_factory=dict)  # language code -> constraint_message
    list_name: Optional[str] = None  # required for select_one / select_multiple
    choices: Optional[List[XLSFormChoice]] = None  # inline choices for this field's list
    appearance: Optional[str] = None  # e.g. "likert" (a rating scale), "multiline" (a comments box)
    default: Optional[str] = None  # pre-filled answer


@dataclass
class XLSFormGroup:
    name: str
    label: str
    labels: Dict[str, str] = field(default_factory=dict)
    relevant: Optional[str] = None
    children: List["XLSFormNode"] = field(default_factory=list)


@dataclass
class XLSFormRepeat:
    name: str
    label: str
    labels: Dict[str, str] = field(default_factory=dict)
    relevant: Optional[str] = None
    children: List["XLSFormNode"] = field(default_factory=list)


XLSFormNode = Union[XLSFormField, XLSFormGroup, XLSFormRepeat]


class XLSFormValidationError(ValueError):
    """Raised with every problem found, so callers can show them all at once."""

    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("Invalid XLSForm:\n" + "\n".join(f"- {e}" for e in errors))


# ============================== CASCADING CHOICES ==============================
#
# A cascading select (e.g. center_name filtered by organization) keeps its
# parent's value in an extra choices-sheet column named after the parent's
# list (`organization`). KoboToolbox's form builder counts EVERY column named
# after another choice list as a cascade reference, and refuses to load the
# form ("cascading choices can only reference one choice list") when a list
# has two - e.g. a 3-level office -> organization -> center_name cascade whose
# center_name rows carry both `office` and `organization` while its
# choice_filter only reads `organization`.

_SELECT_BASE_TYPES = {"select_one", "select_multiple", "rank"}
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_REFERENCE_RE = re.compile(r"\$\{[^}]*\}")
# A whole bare name - not a ${ref}, a path step (/x, ../x), a prefix:name, or a function call.
_BARE_NAME_RE = re.compile(r"(?<![\w./$:])([A-Za-z_]\w*)\b(?!\s*\()")


def choice_filter_columns(choice_filter: Optional[str], columns: Iterable[str]) -> Set[str]:
    """The choices-sheet columns (out of `columns`) that a choice_filter
    reads, e.g. {"organization"} for "organization=${organization}"."""
    if not choice_filter:
        return set()
    text = _REFERENCE_RE.sub(" ", _QUOTED_RE.sub(" ", str(choice_filter)))
    return {match.group(1) for match in _BARE_NAME_RE.finditer(text)} & set(columns)


def _select_list_name(type_value) -> Optional[str]:
    """"select_one center_name" -> "center_name"; None for any other type."""
    parts = str(type_value or "").split()
    return parts[1] if len(parts) > 1 and parts[0] in _SELECT_BASE_TYPES else None


def prune_cascade_columns(survey_rows: List[dict], choice_rows: List[dict]) -> List[dict]:
    """For every select question with a choice_filter, keeps on its choice
    list only the parent column(s) that filter reads, and drops any other
    column named after another choice list. Choice names, every other column
    and the filter expressions themselves are left as they are, so existing
    submissions still match.

    Rows are flat {column: value} dicts as written to the survey / choices
    sheets (survey "type" like "select_one center_name"). Returns new
    choice rows; lists no filter reads come back unchanged."""
    list_names = {row["list_name"] for row in choice_rows if row.get("list_name")}
    columns_by_list: Dict[str, Set[str]] = {}
    for row in choice_rows:
        columns_by_list.setdefault(row.get("list_name"), set()).update(row)

    used: Dict[str, Set[str]] = {}
    for row in survey_rows:
        list_name = _select_list_name(row.get("type"))
        if list_name in columns_by_list and row.get("choice_filter"):
            used.setdefault(list_name, set()).update(
                choice_filter_columns(row["choice_filter"], columns_by_list[list_name])
            )

    pruned = []
    for row in choice_rows:
        keep = used.get(row.get("list_name"))
        if keep is None:
            pruned.append(row)
            continue
        drop = list_names - {row.get("list_name"), "list_name", "name"} - keep
        pruned.append({key: value for key, value in row.items() if key not in drop})
    return pruned


def choice_list_errors(choice_rows: List[dict]) -> List[str]:
    """What stops KoboToolbox's form builder from loading a form's choices:
    a list with more than one parent column (a filled-in column named after
    another choice list), or a choice name with spaces."""
    errors: List[str] = []
    list_names = {row["list_name"] for row in choice_rows if row.get("list_name")}
    parents: Dict[str, Set[str]] = {}
    for row in choice_rows:
        list_name = row.get("list_name")
        parents.setdefault(list_name, set()).update(
            key for key, value in row.items() if key in list_names and key != list_name and value not in (None, "")
        )
        name = str(row.get("name") or "")
        if re.search(r"\s", name):
            suggestion = re.sub(r"\s+", "_", name.strip())
            errors.append(
                f"Choice '{name}' in list '{list_name}' has spaces in its name - "
                f"replace them with underscores (e.g. '{suggestion}')."
            )
    for list_name, columns in parents.items():
        if len(columns) > 1:
            errors.append(
                f"Choice list '{list_name}' has {len(columns)} parent columns ({', '.join(sorted(columns))}) - "
                "KoboToolbox cascading choices can only reference one choice list. "
                "Keep only the column its choice_filter uses."
            )
    return errors


# ============================== FLATTENING ==============================


@dataclass
class _SurveyRow:
    type: str
    name: str
    label: Optional[str]
    labels: Dict[str, str]
    required: bool
    relevant: Optional[str]
    hint: Optional[str]
    hints: Dict[str, str]
    constraint: Optional[str]
    constraint_message: Optional[str]
    constraint_messages: Dict[str, str]
    appearance: Optional[str] = None
    default: Optional[str] = None


def _flatten(
    nodes: List[XLSFormNode],
) -> Tuple[List[_SurveyRow], Dict[str, List[XLSFormChoice]]]:
    rows: List[_SurveyRow] = []
    choice_lists: Dict[str, List[XLSFormChoice]] = {}

    def visit(node: XLSFormNode) -> None:
        if isinstance(node, XLSFormGroup):
            rows.append(
                _SurveyRow(
                    "begin_group", node.name, node.label, node.labels, False, node.relevant, None, {}, None, None, {}
                )
            )
            for child in node.children:
                visit(child)
            rows.append(_SurveyRow("end_group", "", None, {}, False, None, None, {}, None, None, {}))
        elif isinstance(node, XLSFormRepeat):
            rows.append(
                _SurveyRow(
                    "begin_repeat", node.name, node.label, node.labels, False, node.relevant, None, {}, None, None, {}
                )
            )
            for child in node.children:
                visit(child)
            rows.append(_SurveyRow("end_repeat", "", None, {}, False, None, None, {}, None, None, {}))
        elif isinstance(node, XLSFormField):
            type_cell = node.type
            if node.type in ("select_one", "select_multiple"):
                type_cell = f"{node.type} {node.list_name}"
                if node.choices:
                    choice_lists.setdefault(node.list_name, [])
                    choice_lists[node.list_name].extend(node.choices)
            rows.append(
                _SurveyRow(
                    type_cell,
                    node.name,
                    node.label,
                    node.labels,
                    node.required,
                    node.relevant,
                    node.hint,
                    node.hints,
                    node.constraint,
                    node.constraint_message,
                    node.constraint_messages,
                    node.appearance,
                    node.default,
                )
            )
        else:
            raise TypeError(f"Unsupported XLSForm node: {node!r}")

    for node in nodes:
        visit(node)
    return rows, choice_lists


# ============================== VALIDATION ==============================


def _validate(
    rows: List[_SurveyRow],
    choice_lists: Dict[str, List[XLSFormChoice]],
    languages: Optional[List[Tuple[str, str]]],
) -> List[str]:
    errors: List[str] = []

    seen_names: Dict[str, int] = {}
    for row in rows:
        if not row.name:
            continue  # end_group / end_repeat rows are intentionally nameless
        if not _NAME_RE.match(row.name):
            errors.append(
                f"Invalid name '{row.name}': must start with a letter and contain only "
                "letters, numbers and underscores."
            )
        seen_names[row.name] = seen_names.get(row.name, 0) + 1
    for name, count in seen_names.items():
        if count > 1:
            errors.append(f"Duplicate name '{name}' used {count} times - every field/group/repeat name must be unique.")

    for name in choice_lists:
        if not _NAME_RE.match(name):
            errors.append(f"Invalid choice list name '{name}': must start with a letter and be alphanumeric/underscore.")

    for row in rows:
        base_type = row.type.split(" ", 1)[0]
        if base_type in ("begin_group", "end_group", "begin_repeat", "end_repeat"):
            continue
        if base_type not in FIELD_TYPES:
            errors.append(f"Unknown type '{base_type}' on field '{row.name}'.")
            continue
        if base_type in ("select_one", "select_multiple"):
            parts = row.type.split(" ", 1)
            list_name = parts[1] if len(parts) > 1 and parts[1] else None
            if not list_name:
                errors.append(f"Field '{row.name}' is {base_type} but has no list_name.")
            elif list_name not in choice_lists or not choice_lists[list_name]:
                errors.append(
                    f"Field '{row.name}' references choice list '{list_name}', "
                    "which has no rows in the choices sheet."
                )

    for list_name, choices in choice_lists.items():
        choice_names = [c.name for c in choices]
        dupes = {n for n in choice_names if choice_names.count(n) > 1}
        for n in dupes:
            errors.append(f"Choice list '{list_name}' has duplicate option name '{n}'.")
    errors.extend(choice_list_errors(
        [{"list_name": list_name, "name": c.name} for list_name, choices in choice_lists.items() for c in choices]
    ))

    if languages:
        codes = [code for _label, code in languages]
        if len(codes) != len(set(codes)):
            errors.append("Duplicate language codes passed to build_xlsform_workbook().")

    return errors


# ============================== WORKBOOK BUILD ==============================

_BASE_SURVEY_COLUMNS = ["type", "name"]
_MID_SURVEY_COLUMNS = ["required", "relevant"]
_END_SURVEY_COLUMNS = ["constraint"]


def build_xlsform_workbook(
    nodes: List[XLSFormNode],
    form_title: str,
    form_id: str,
    version: Optional[str] = None,
    languages: Optional[List[Tuple[str, str]]] = None,
) -> bytes:
    """Builds the .xlsx bytes for an XLSForm.

    `languages` is a list of (display_name, code) pairs, e.g.
    [("English", "en"), ("Arabic", "ar")]. When given, "label" columns in
    both the survey and choices sheets become one "label::<Name> (<code>)"
    column per language (the XLSForm convention KoboToolbox expects), and
    every field/choice must supply that language in its `labels` dict.
    When omitted, a single plain "label" column is used instead.

    Raises XLSFormValidationError (with every problem found) instead of
    writing a form that KoboToolbox would reject.
    """
    if not form_title or not form_title.strip():
        raise XLSFormValidationError(["form_title is required."])
    if not form_id or not _NAME_RE.match(form_id):
        raise XLSFormValidationError([f"form_id '{form_id}' must start with a letter and be alphanumeric/underscore."])

    rows, choice_lists = _flatten(nodes)
    errors = _validate(rows, choice_lists, languages)

    label_columns: List[str] = ["label"] if not languages else [f"label::{name} ({code})" for name, code in languages]
    hint_columns: List[str] = ["hint"] if not languages else [f"hint::{name} ({code})" for name, code in languages]
    constraint_message_columns: List[str] = (
        ["constraint_message"]
        if not languages
        else [f"constraint_message::{name} ({code})" for name, code in languages]
    )

    if languages:
        for row in rows:
            if row.type in ("end_group", "end_repeat"):
                continue
            for _name, code in languages:
                if code not in row.labels:
                    errors.append(f"Field '{row.name}' is missing a '{code}' label for the declared languages.")
        for list_name, choices in choice_lists.items():
            for choice in choices:
                for _name, code in languages:
                    if code not in choice.labels:
                        errors.append(
                            f"Choice '{choice.name}' in list '{list_name}' is missing a '{code}' label."
                        )

    if errors:
        raise XLSFormValidationError(errors)

    wb = Workbook()

    survey_ws = wb.active
    survey_ws.title = "survey"
    # Only forms that use them get these columns, so every other export keeps its layout.
    extra_columns = [column for column in ("appearance", "default") if any(getattr(row, column) for row in rows)]
    survey_headers = (
        _BASE_SURVEY_COLUMNS
        + label_columns
        + _MID_SURVEY_COLUMNS
        + hint_columns
        + _END_SURVEY_COLUMNS
        + constraint_message_columns
        + extra_columns
    )
    survey_ws.append(survey_headers)
    for cell in survey_ws[1]:
        cell.font = _HEADER_FONT

    for row in rows:
        label_values = (
            [row.label or ""] if not languages else [row.labels.get(code, "") for _name, code in languages]
        )
        hint_values = [row.hint or ""] if not languages else [row.hints.get(code, "") for _name, code in languages]
        constraint_message_values = (
            [row.constraint_message or ""]
            if not languages
            else [row.constraint_messages.get(code, "") for _name, code in languages]
        )
        survey_ws.append(
            [row.type, row.name]
            + label_values
            + ["true" if row.required else "", row.relevant or ""]
            + hint_values
            + [row.constraint or ""]
            + constraint_message_values
            + [getattr(row, column) or "" for column in extra_columns]
        )
    for i, _header in enumerate(survey_headers, start=1):
        survey_ws.column_dimensions[get_column_letter(i)].width = 22

    choices_ws = wb.create_sheet("choices")
    choices_headers = ["list_name", "name"] + label_columns
    choices_ws.append(choices_headers)
    for cell in choices_ws[1]:
        cell.font = _HEADER_FONT
    for list_name, choices in choice_lists.items():
        for choice in choices:
            label_values = (
                [choice.label] if not languages else [choice.labels.get(code, "") for _name, code in languages]
            )
            choices_ws.append([list_name, choice.name] + label_values)
    for i, _header in enumerate(choices_headers, start=1):
        choices_ws.column_dimensions[get_column_letter(i)].width = 22

    settings_ws = wb.create_sheet("settings")
    settings_headers = ["form_title", "form_id", "version"]
    settings_values = [form_title, form_id, version or ""]
    if languages:
        # Tells Kobo/Enketo which language column is active by default -
        # without it, a single-language form still renders, but naming it
        # explicitly matches the "Name (code)" the label column itself uses.
        default_name, default_code = languages[0]
        settings_headers.append("default_language")
        settings_values.append(f"{default_name} ({default_code})")
    settings_ws.append(settings_headers)
    for cell in settings_ws[1]:
        cell.font = _HEADER_FONT
    settings_ws.append(settings_values)
    for i in range(1, len(settings_headers) + 1):
        settings_ws.column_dimensions[get_column_letter(i)].width = 22

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
