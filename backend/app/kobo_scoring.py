"""Scores KoboToolbox submissions against a user-supplied scoring reference
workbook ("Answer" | "Score" columns - a single answer-to-score lookup
reused across every question, not tied to a specific question).

For each question that has at least one answer matching the reference, the
answer text itself is replaced by its matched score. Questions with no
matching answers anywhere in the data (free-text fields, names, etc.) are
left untouched. An answer with no matching rule is never silently scored as
0 - its cell is flagged "Unmatched: <original answer>" (and reported
separately) so it can be corrected instead. A Total Score column is added
at the end.

Kobo stores select_one/select_multiple answers as internal choice names,
not their labels - and a select_multiple answer packs every choice picked
into one space-separated string with no separator to split on. Both are
translated back to label(s) (using the question's choice list from the
form definition) before matching against the reference; a select_multiple
with several picks sums each one's score.

"A lot of difficulty" and "Cannot do at all" answers are the exception: see
SEVERE_DIFFICULTY_SCORE. Their "No" and "Some difficulty" answers score 0.

A question the file doesn't score but whose answers are already scores
(numbers) is added to the total as it is: see _already_scored.
"""

import json
import math
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

from . import excel_style as style
from . import question_bank_db
from . import storage
from .config import SCORING_ADDED_FILE, SCORING_REFERENCE_DIR, SCORING_REFERENCE_FILE, SCORING_REFERENCE_META
from .excel_loader import _parse_score_cell

UNMATCHED_LABEL = "Unmatched"

_TITLE_ROW = 1
_SUBTITLE_ROW = 2
_HEADER_ROW = 3
_FIRST_DATA_ROW = 4


class ScoringError(Exception):
    """Raised when the scoring rules file itself can't be used at all
    (missing/empty/wrong columns) - as opposed to individual bad rows,
    which are skipped and reported as warnings instead."""


# Header words that mark the score column / the answer column(s) / the
# question column, in English and Arabic. "Maximum score" / "Total score"
# columns are never the per-answer score.
_SCORE_HEADER = re.compile(
    r"\b(?:scores?|scoring|points?|pts|marks?|grades?|weights?)\b|نقاط|نقطة|درجة|درجات|علامة|علامات|التنقيط|النتيجة",
    re.I,
)
_NOT_SCORE_HEADER = re.compile(r"\b(?:max(?:imum)?|min(?:imum)?|total|sum)\b|القصوى|الدنيا|المجموع|الإجمالي|الاجمالي|الكلي", re.I)
_ANSWER_HEADER = re.compile(
    r"\b(?:answers?|responses?|options?|choices?|labels?)\b|label::|إجاب|اجاب|الجواب|جواب|خيار|الرد",
    re.I,
)
_QUESTION_HEADER = re.compile(r"\b(?:questions?|items?)\b|سؤال|السؤال|الأسئلة|الاسئلة|البند", re.I)

# Scores written inside a text cell: "Yes (1)", "Yes = 1", "Yes: 1".
_INLINE_PAREN = re.compile(r"([^()\n]+?)\s*\(\s*(-?\d+(?:\.\d+)?)\s*\)")
_INLINE_EQUALS = re.compile(r"([^=:\n]+?)\s*[=:]\s*(-?\d+(?:\.\d+)?)(?![\d.])")
_LIST_SEPARATORS = " \t/,;،|-–•☐□■*"
_HEADER_SEARCH_ROWS = 30


def normalize_answer(text: object) -> str:
    """The form an answer is matched in: case, spacing (also around
    commas), Arabic or Latin commas, dash style and a leading checkbox/bullet
    don't matter ("☐ No,no difficulty " == "no, no difficulty", "1–3" ==
    "1-3", "لا،لا" == "لا, لا")."""
    text = str(text).replace("،", ",").replace("؛", ";").replace("–", "-").replace("—", "-")
    text = re.sub(r"\s*([,;])\s*", r"\1 ", " ".join(text.split()))
    return text.strip().lstrip("☐□■•*- ").lower()


def question_key(text: object) -> str:
    """The form a question is matched in: no "1-" / "a)" numbering, no
    trailing "?" / ":", case and spacing ignored - so "1-Do you have
    difficulty seeing?" in the Excel matches Kobo's "Do you have difficulty
    seeing?"."""
    key = " ".join(str(text).split()).lower()
    key = re.sub(r"^(?:\d+|[a-z])\s*[-.)–]\s*", "", key)
    return key.rstrip("?؟:. ")


def _number(value: object) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _inline_scores(text: object) -> List[Tuple[str, float]]:
    """Every "answer (score)" / "answer = score" written inside one cell -
    one per line ("No, no difficulty (0)\\nYes, some difficulty (1)") or
    several on a line ("Yes (1) / No (0)"). A line that groups answers
    sharing one score ("51-75% / 75-100% =2") gives each of them that score."""
    if not isinstance(text, str):
        return []
    pairs: List[Tuple[str, float]] = []
    for line in text.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        for pattern in (_INLINE_PAREN, _INLINE_EQUALS):
            # A label needs a letter or digit - so ">= 300 = 0" is one
            # answer, not ">" scoring 300.
            matches = [
                (m.group(1).strip(_LIST_SEPARATORS), float(m.group(2)))
                for m in pattern.finditer(line)
                if re.search(r"\w", m.group(1))
            ]
            if len(matches) > 1:
                pairs.extend(matches)
                break
        else:
            for option in _parse_score_cell(line):
                if option.points is not None:
                    pairs.append((option.label, option.points))
    return pairs


def _full_choice(label: str, answers: List[object]) -> Optional[str]:
    """The row's choice a shortened score label stands for ("<150" in the
    score cell, "<150 USD" in the choices cell), when exactly one fits."""
    key = normalize_answer(label)
    choices = {
        normalize_answer(part): " ".join(part.split())
        for answer in answers
        for part in re.split(r"\n|/", str(answer))
        if part.strip()
    }
    if key in choices:
        return None
    fits = [text for norm, text in choices.items() if norm.startswith(key)]
    return fits[0] if len(fits) == 1 else None


def _read_sheets(file_bytes: bytes) -> List[Tuple[str, List[tuple]]]:
    """Every sheet as (name, rows of cell values) - .xlsx through openpyxl,
    old .xls through xlrd."""
    if file_bytes[:4] == b"\xd0\xcf\x11\xe0":  # OLE2 container = Excel 97-2003 .xls
        try:
            import xlrd
        except ImportError as error:  # pragma: no cover - environment issue
            raise ScoringError("Old .xls files can't be read on this server - save it as .xlsx and upload again.") from error
        try:
            book = xlrd.open_workbook(file_contents=file_bytes)
        except Exception as error:
            raise ScoringError(f"Could not read the scoring Excel file: {error}") from error
        return [
            (sheet.name, [tuple(None if v == "" else v for v in sheet.row_values(r)) for r in range(sheet.nrows)])
            for sheet in book.sheets()
        ]
    try:
        wb = load_workbook(BytesIO(file_bytes), data_only=True)
    except Exception as error:
        raise ScoringError(f"Could not read the scoring Excel file: {error}") from error
    return [(ws.title, list(ws.iter_rows(values_only=True))) for ws in wb.worksheets]


def _header_text(cell: object) -> str:
    return " ".join(str(cell).split()) if cell is not None else ""


def _find_columns(rows: List[tuple]) -> Optional[dict]:
    """The header row (searched for in the first rows, so a title or a blank
    line above it is fine) and which columns hold the score, the answer(s)
    and the question. None when the sheet has no score column."""
    for index, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
        headers = [_header_text(cell) for cell in row or ()]
        filled = [i for i, text in enumerate(headers) if text]
        score_col = next(
            (
                i for i in filled
                if len(headers[i]) <= 40 and _SCORE_HEADER.search(headers[i]) and not _NOT_SCORE_HEADER.search(headers[i])
            ),
            None,
        )
        if score_col is None or len(filled) < 2:  # a lone "Scoring" title isn't a header row
            continue
        others = [i for i in filled if i != score_col and not _NOT_SCORE_HEADER.search(headers[i])]
        question_col = next((i for i in others if _QUESTION_HEADER.search(headers[i])), None)
        answer_cols = [i for i in others if i != question_col and _ANSWER_HEADER.search(headers[i])]
        if not answer_cols:
            # An unrecognised header ("Ansewr", "Item text"...): the single
            # other column, else the nearest one left of the score.
            rest = [i for i in others if i != question_col]
            left = [i for i in rest if i < score_col]
            answer_cols = rest if len(rest) == 1 else left[-1:]
        return {"header_row": index, "score": score_col, "answers": answer_cols, "question": question_col}
    return None


def parse_scoring_rules(file_bytes: bytes) -> Tuple[List[dict], Dict[object, float], List[str]]:
    """Reads the scoring workbook - every sheet, whatever its layout - and
    returns (rules, lookup, warnings).

    Accepted layouts (headers in English or Arabic, on any of the first
    rows):
      * "Answer | Score" - a plain answer-to-score table;
      * "Question | Choices | Score" - a questionnaire with a score per
        answer, the score either a number or written inside the cell
        ("No, no difficulty (0)\\nYes, some difficulty (1)");
      * an XLSForm choices sheet with a score column (every label:: column
        is taken);
      * no score column at all, but answers written with their score
        ("Yes (1) / No (0)") - picked up from any cell.

    `rules` is every rule in file order (for the UI preview). `lookup` maps
    normalize_answer(answer) -> score for every question, plus
    (question_key(question), normalize_answer(answer)) -> score when the
    file says which question an answer belongs to - so "Yes" can score 1
    on one question and 0 on another. `warnings` lists rows that were
    skipped."""
    sheets = _read_sheets(file_bytes)
    if not any(rows for _name, rows in sheets):
        raise ScoringError("The scoring file is empty.")

    rules: List[dict] = []
    lookup: Dict[object, float] = {}
    warnings: List[str] = []
    conflicts: Dict[str, set] = {}
    multi_sheet = len(sheets) > 1

    def add(answer: object, score: float, question: Optional[str], where: str) -> None:
        answer_text = " ".join(str(answer).split())
        key = normalize_answer(answer_text)
        if not key:
            return
        if question:
            pair = (question_key(question), key)
            if pair in lookup:
                return
            lookup[pair] = score
        if key not in lookup:
            lookup[key] = score
        elif lookup[key] != score:
            if not question:
                warnings.append(f"{where}: duplicate rule for \"{answer_text}\" - the first one is used.")
                return
            conflicts.setdefault(answer_text, {lookup[key]}).add(score)
        elif not question:
            return  # the same rule twice
        rule = {"answer": answer_text, "score": score}
        if question:
            rule["question"] = " ".join(str(question).split())
        rules.append(rule)

    found_header = False
    for sheet_name, rows in sheets:
        columns = _find_columns(rows)
        if columns is None:
            continue
        found_header = True
        score_col, answer_cols, question_col = columns["score"], columns["answers"], columns["question"]
        current_question: Optional[str] = None
        for row_number, row in enumerate(rows[columns["header_row"] + 1:], start=columns["header_row"] + 2):
            if row is None or all(cell is None or str(cell).strip() == "" for cell in row):
                continue
            where = f"{sheet_name} row {row_number}" if multi_sheet else f"Row {row_number}"

            def cell(i: Optional[int]) -> object:
                if i is None or i >= len(row) or row[i] is None or not str(row[i]).strip():
                    return None
                return row[i]

            if question_col is not None and cell(question_col) is not None:
                current_question = str(cell(question_col))
            answers = [cell(i) for i in answer_cols if cell(i) is not None]
            score = cell(score_col)

            if score is None:
                pairs = [pair for answer in answers for pair in _inline_scores(answer)]
                if not pairs and answers and question_col is None:
                    warnings.append(f"{where}: no score given for \"{answers[0]}\" - skipped.")
                for answer, points in pairs:
                    add(answer, points, current_question, where)
                continue

            points = _number(score)
            if points is not None:
                for answer in answers:
                    add(answer, points, current_question, where)
                continue

            pairs = _inline_scores(score)  # the score cell names its answers
            if pairs:
                for answer, points in pairs:
                    add(answer, points, current_question, where)
                    full = _full_choice(answer, answers)
                    if full:
                        add(full, points, current_question, where)
            elif answers:
                warnings.append(f"{where}: score \"{score}\" for \"{answers[0]}\" isn't a number - skipped.")

    if not found_header:
        # No score column anywhere: take answers written with their score
        # ("Yes (1) / No (0)") from any cell - at least two per cell, so a
        # stray "Grade (5)" isn't mistaken for a rule. The row's first text
        # cell before it is the question.
        for sheet_name, rows in sheets:
            for row_number, row in enumerate(rows, start=1):
                question = None
                for value in row or ():
                    pairs = _inline_scores(value)
                    if len(pairs) >= 2:
                        where = f"{sheet_name} row {row_number}" if multi_sheet else f"Row {row_number}"
                        for answer, points in pairs:
                            add(answer, points, question, where)
                    elif question is None and isinstance(value, str) and value.strip() and _number(value) is None:
                        question = value

    for answer, scores in conflicts.items():
        listed = ", ".join(f"{score:g}" for score in sorted(scores))
        warnings.append(
            f"\"{answer}\" scores differently on different questions ({listed}) - each question uses its own score; "
            "a question that isn't in the file uses the first one."
        )

    if not rules:
        raise ScoringError(
            "No scores were found in the file. Add a \"Score\" column next to the answers, "
            "or write the score after each answer, e.g. \"Yes (1)\"."
        )

    return rules, lookup, warnings


# ---- saved scores: one workspace per user
#
# Everyone starts from the same scores (the starting set: user_id None, the
# Excel and typed answers kept without a user) and changes only their own
# copy. A user's own Excel / typed answers replace the starting ones for that
# user alone, and so does deleting them - the deletion is saved as theirs, so
# the starting set isn't touched and doesn't come back for them. The Excel
# and the typed answers are separate: changing one leaves the other.
#
# On the cloud (MONGODB_URI) they're in MongoDB's "scoring" collection:
# "reference" / "added_scores", or "reference:<user id>" / "added_scores:<user
# id>". Locally, files in SCORING_REFERENCE_DIR or its users/<user id>.


def _doc_id(name: str, user_id: Optional[int]) -> str:
    return name if user_id is None else f"{name}:{int(user_id)}"


def _paths(user_id: Optional[int]) -> Tuple[Path, Path, Path]:
    """The Excel, its meta and the typed answers."""
    if user_id is None:
        return SCORING_REFERENCE_FILE, SCORING_REFERENCE_META, SCORING_ADDED_FILE
    folder = SCORING_REFERENCE_DIR / "users" / str(int(user_id))
    return tuple(folder / path.name for path in (SCORING_REFERENCE_FILE, SCORING_REFERENCE_META, SCORING_ADDED_FILE))


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_reference(file_bytes: bytes, original_filename: str, user_id: Optional[int] = None) -> None:
    """Saves an uploaded scoring workbook, replacing the one this user had -
    so it's there on the next page load and doesn't need to be uploaded
    before every calculation."""
    meta = {"original_filename": original_filename, "uploaded_at": datetime.now(timezone.utc).isoformat()}
    if storage.using_mongo():
        doc_id = _doc_id("reference", user_id)
        storage.database()["scoring"].replace_one({"_id": doc_id}, {"_id": doc_id, "file": file_bytes, **meta}, upsert=True)
        return
    file_path, meta_path, _added_path = _paths(user_id)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(file_bytes)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def clean_added_scores(rows: List[dict]) -> List[dict]:
    """The answers typed into the Add Score popup, ready to save. A row that
    can't be used raises ScoringError instead of being dropped - these are
    the user's own entries, and the scoring must be exactly what they added."""
    added: Dict[str, dict] = {}
    for number, row in enumerate(rows, start=1):
        answer = " ".join(str(row.get("answer") or "").split())
        score = _number(row.get("score"))
        if not normalize_answer(answer):
            raise ScoringError(f"Row {number} has no answer.")
        if score is None or not math.isfinite(score):
            raise ScoringError(f"\"{answer}\" needs a score that is a number.")
        key = normalize_answer(answer)
        if key in added and added[key]["score"] != score:
            raise ScoringError(f"\"{answer}\" has two different scores ({added[key]['score']:g} and {score:g}) - keep one.")
        added.setdefault(key, {"answer": answer, "score": score})
    return list(added.values())


def save_added_scores(rows: List[dict], user_id: Optional[int] = None) -> None:
    """Saves this user's typed answers (cleaned by clean_added_scores); none
    means they deleted them. The uploaded workbook isn't touched."""
    if not rows and user_id is None:
        delete_added_scores()
        return
    if storage.using_mongo():
        doc_id = _doc_id("added_scores", user_id)
        storage.database()["scoring"].replace_one({"_id": doc_id}, {"_id": doc_id, "rows": rows}, upsert=True)
        return
    added_path = _paths(user_id)[2]
    added_path.parent.mkdir(parents=True, exist_ok=True)
    added_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def load_added_scores(user_id: Optional[int] = None) -> List[dict]:
    """This user's typed answers, or the starting ones if they never changed
    them."""
    for owner in dict.fromkeys((user_id, None)):
        if storage.using_mongo():
            doc = storage.database()["scoring"].find_one({"_id": _doc_id("added_scores", owner)})
            if doc:
                return list(doc["rows"])
        else:
            added_path = _paths(owner)[2]
            if added_path.exists():
                return _read_json(added_path, [])
    return []


def delete_added_scores(user_id: Optional[int] = None) -> None:
    if user_id is not None:
        save_added_scores([], user_id)  # theirs, and empty
    elif storage.using_mongo():
        storage.database()["scoring"].delete_one({"_id": "added_scores"})
    else:
        SCORING_ADDED_FILE.unlink(missing_ok=True)


def apply_added_scores(lookup: Dict[object, float], added: List[dict]) -> Dict[object, float]:
    """The workbook's lookup with the typed answers on top: a typed answer
    scores what the user typed on every question, even where the workbook
    gives that answer its own score per question."""
    typed = {normalize_answer(row["answer"]): row["score"] for row in added}
    merged = {key: score for key, score in lookup.items() if not (isinstance(key, tuple) and key[1] in typed)}
    merged.update(typed)
    return merged


# The same answer worded differently in the scoring Excel, the Question Bank
# and real KoboToolbox forms, which the bank's option lists don't cover.
_ANSWER_WORDINGS = {
    "<150": ["less than 150 usd"],
    "150-300": ["150-300 usd"],
    ">= 300": ["300 usd or more"],
    "disabled people": ["persons with disabilities"],
    "كبار السن": ["عدد كبار السن"],
    "الأشخاص ذوو الإعاقة": ["الأشخاص ذوي الإعاقة"],
    "الناجون/الناجيات من حوادث العنف الجنسي والعنف القائم على النوع الاجتماعي أو التعذيب أو الاتجار بالبشر": ["الناجون/الناجيات من حوادث العنف الجنسي والعنف القائم على النوع الاجتماعي"],
    "لا أستطيع القيام بذلك إطلاقًا": ["لا أستطيع الرؤية إطلاقًا", "لا أستطيع السمع إطلاقًا", "لا أستطيع التواصل إطلاقًا"],
}
_YES_NO_PREFIX = re.compile(r"^(?:yes|no|نعم|لا), (.+)$")


def _bank_rows() -> List[dict]:
    """The Question Bank's rows - the app's own English / Arabic pairs. Empty
    if it can't be read: scoring still works within one language."""
    try:
        question_bank_db.sync_if_changed()
        return [dict(row) for row in question_bank_db.fetch_all()]
    except (sqlite3.Error, OSError):
        return []


def _bank_translations() -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """(answers, questions): each normalized English text -> its Arabic
    twin(s), and each Arabic one -> its English twin(s). Options pair up by
    position, so a row whose two lists differ in length is left out."""
    answers: Dict[str, Set[str]] = {}
    questions: Dict[str, Set[str]] = {}
    for row in _bank_rows():
        if row.get("question_en") and row.get("question_ar"):
            english, arabic = question_key(row["question_en"]), question_key(row["question_ar"])
            questions.setdefault(english, set()).add(arabic)
            questions.setdefault(arabic, set()).add(english)
        options_en = [line for line in (row.get("options_en") or "").split("\n") if line.strip()]
        options_ar = [line for line in (row.get("options_ar") or "").split("\n") if line.strip()]
        if len(options_en) == len(options_ar):
            for option_en, option_ar in zip(options_en, options_ar):
                english, arabic = normalize_answer(option_en), normalize_answer(option_ar)
                answers.setdefault(english, set()).add(arabic)
                answers.setdefault(arabic, set()).add(english)
    return answers, questions


def _answer_variants(answer: str, translations: Dict[str, Set[str]]) -> Set[str]:
    """Everything that counts as this answer: the parts of a grouped
    "Borrowing/Begging/None", its other wordings, its twin in the other
    language, and - since some forms leave the yes/no off - "no difficulty"
    for "No, no difficulty"."""
    variants = {answer}
    if "/" in answer:
        variants.update(normalize_answer(part) for part in answer.split("/") if part.strip())

    def wordings(keys: Set[str]) -> Set[str]:
        return keys | {normalize_answer(other) for key in keys for other in _ANSWER_WORDINGS.get(key, [])}

    variants = wordings(variants)
    variants = wordings(variants | {twin for key in variants for twin in translations.get(key, ())})
    variants |= {match.group(1) for match in map(_YES_NO_PREFIX.match, variants) if match}
    return variants


def _with_translations(lookup: Dict[object, float]) -> Dict[object, float]:
    """The lookup, also scoring each answer's other wordings and its twin in
    the other language - so a base Excel in English scores Arabic responses.
    What the file itself says is never overwritten."""
    answers, questions = _bank_translations()
    expanded = dict(lookup)
    for key, score in lookup.items():
        if isinstance(key, tuple):
            question, answer = key
            for q in {question} | questions.get(question, set()):
                for variant in _answer_variants(answer, answers):
                    expanded.setdefault((q, variant), score)
        else:
            for variant in _answer_variants(key, answers):
                expanded.setdefault(variant, score)
    return expanded


def load_scoring_lookup(user_id: Optional[int] = None) -> Tuple[Dict[object, float], List[str]]:
    """What this user's calculation scores with: the saved workbook (if any),
    also matching its answers in the other language, and the typed answers
    (if any) on top. Raises ScoringError if there's neither."""
    added = load_added_scores(user_id)
    reference = find_reference(user_id)
    lookup: Dict[object, float] = {}
    warnings: List[str] = []
    if reference is not None:
        _rules, lookup, warnings = parse_scoring_rules(reference[0])
        lookup = _with_translations(lookup)
    elif not added:
        raise ScoringError("No scores have been added yet.")
    return apply_added_scores(lookup, added), warnings


def find_reference(user_id: Optional[int] = None) -> Optional[Tuple[bytes, dict]]:
    """(file_bytes, meta) of this user's workbook - the starting one if they
    never changed it - or None if there isn't one."""
    for owner in dict.fromkeys((user_id, None)):
        if storage.using_mongo():
            doc = storage.database()["scoring"].find_one({"_id": _doc_id("reference", owner)})
            if doc:
                if doc.get("deleted"):
                    return None
                return bytes(doc["file"]), {"original_filename": doc.get("original_filename"), "uploaded_at": doc.get("uploaded_at")}
        else:
            file_path, meta_path, _added_path = _paths(owner)
            meta = _read_json(meta_path, {})
            if meta.get("deleted"):
                return None
            if file_path.exists():
                return file_path.read_bytes(), meta
    return None


def reference_exists(user_id: Optional[int] = None) -> bool:
    return find_reference(user_id) is not None


def load_reference(user_id: Optional[int] = None) -> Tuple[bytes, dict]:
    """find_reference(), raising ScoringError if there isn't one."""
    reference = find_reference(user_id)
    if reference is None:
        raise ScoringError("No scoring reference has been uploaded yet.")
    return reference


def delete_reference(user_id: Optional[int] = None) -> None:
    if storage.using_mongo():
        scoring, doc_id = storage.database()["scoring"], _doc_id("reference", user_id)
        if user_id is None:
            scoring.delete_one({"_id": doc_id})
        else:
            scoring.replace_one({"_id": doc_id}, {"_id": doc_id, "deleted": True}, upsert=True)
        return
    file_path, meta_path, _added_path = _paths(user_id)
    if user_id is None:
        meta_path.unlink(missing_ok=True)
    else:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps({"deleted": True}), encoding="utf-8")
    file_path.unlink(missing_ok=True)


def delete_workspace(user_id: int) -> None:
    """Drops a removed account's own scores. The starting set stays."""
    if storage.using_mongo():
        storage.database()["scoring"].delete_many(
            {"_id": {"$in": [_doc_id("reference", user_id), _doc_id("added_scores", user_id)]}})
        return
    shutil.rmtree(_paths(user_id)[0].parent, ignore_errors=True)


def _flatten(submission: dict) -> Dict[str, object]:
    """Kobo keys grouped questions as "group/question" - collapse to the
    leaf name so submissions match the scoring rules and form questions,
    which both use the plain question name."""
    return {key.rsplit("/", 1)[-1]: value for key, value in submission.items()}


def _choice_alternatives(question: dict, name: str) -> List[str]:
    """Every label a choice has - one per form language, so an Arabic
    scoring file matches a form whose first language is English - with
    the label shown in results first."""
    labels = (question.get("choice_labels") or {}).get(name) or []
    first = (question.get("choices") or {}).get(name, name)
    return [first] + [label for label in labels if label != first]


def _resolve_labels(question: dict, raw_value: object) -> List[List[str]]:
    """Translates a raw submitted value into the label(s) it represents,
    so matching can happen in the same terms as the scoring reference -
    one list of alternative labels (its translations) per selected answer.
    select_multiple is the only case with more than one answer: Kobo joins
    every selected choice's internal name into one space-separated string
    (e.g. "elderly disabled plw"), not the labels the reference uses."""
    if raw_value in (None, ""):
        return []
    if question.get("type") == "select_multiple":
        return [_choice_alternatives(question, token) for token in str(raw_value).split()]
    if question.get("type") == "select_one":
        return [_choice_alternatives(question, str(raw_value))]
    return [[str(raw_value)]]


def _plain_answer_parts(question_keys: List[str], text: str, rules_lookup: Dict[object, float]) -> List[List[str]]:
    """A typed / exported answer as the answer(s) to score: the whole text
    when the file scores it, else - for a pick-several answer exported as
    one cell ("Elderly people; Disabled people") - its parts, if every one
    of them is scored. Falls back to the whole text (then flagged)."""
    scored = lambda part: _lookup_score(question_keys, [part], rules_lookup) is not None
    if not scored(text):
        for separator in ("\n", ";", "،", ","):
            parts = [part.strip() for part in text.split(separator) if part.strip()]
            if len(parts) > 1 and all(scored(part) for part in parts):
                return [[part] for part in parts]
        # Kobo joins picks with plain spaces ("Elderly people Disabled
        # people"): split the words into the fewest scored answers.
        words = text.split()
        best: List[Optional[List[str]]] = [[]] + [None] * len(words)
        for end in range(1, len(words) + 1):
            for start in range(end):
                phrase = " ".join(words[start:end])
                if best[start] is not None and scored(phrase) and (best[end] is None or len(best[start]) + 1 < len(best[end])):
                    best[end] = best[start] + [phrase]
        if best[-1] and len(best[-1]) > 1:
            return [[part] for part in best[-1]]
    return [[text]]


def _question_keys(question: dict) -> List[str]:
    labels = [question.get("label"), *(question.get("labels") or []), question.get("name")]
    return list(dict.fromkeys(question_key(label) for label in labels if label))


def _lookup_score(question_keys: List[str], alternatives: List[str], rules_lookup: Dict[object, float]) -> Optional[float]:
    """The answer's score for this question if the file gives one, else
    the answer's score shared by every question, else None."""
    answers = [normalize_answer(label) for label in alternatives]
    # Some exported answers carry the end of the question before them
    # ("... in a safe place. Yes, everyone has one").
    answers += [answer.rsplit(". ", 1)[1] for answer in answers if ". " in answer]
    for q_key in question_keys:
        for answer in answers:
            if (q_key, answer) in rules_lookup:
                return rules_lookup[(q_key, answer)]
    for answer in answers:
        if answer in rules_lookup:
            return rules_lookup[answer]
    return None


# "Yes, a lot of difficulty" / "Cannot do at all" (seeing, hearing,
# walking...), in both languages: worth SEVERE_DIFFICULTY_SCORE whatever the
# scoring file gives them, and counted once per respondent - one such answer
# or several, of either kind, add the same points to the total.
SEVERE_DIFFICULTY_SCORE = 5.0
_SEVERE_DIFFICULTY = re.compile(
    r"^(?:(?:yes|نعم)[, ]+)?(?:a lot of difficulty|صعوبة كبيرة)$"
    r"|^(?:no, )?cannot (?:do|see|hear|walk|communicate)(?: it| this| that)?(?: at all)?$"
    r"|^لا [أا]ستطيع .*[إا]طلاق[اً]*$"
)
# The same questions' other two answers are worth nothing, whatever the
# scoring file gives them.
_MILD_DIFFICULTY = re.compile(
    r"^(?:(?:yes|no|نعم|لا)[, ]+)?(?:(?:some|no) difficulty|بعض الصعوبة|لا توجد صعوبة)$"
)


# The communicating question is the exception: its answers add up like any
# other, at their own scores.
_COMMUNICATING = re.compile(r"difficulty communicating|صعوبة في التواصل")
_COMMUNICATING_LOT_SCORE = 2.0
_COMMUNICATING_CANNOT_SCORE = 3.0


def _communicating_score(alternatives: List[str]) -> float:
    """The points of an answer _is_severe_difficulty() says yes to."""
    is_lot = any("a lot of" in normalize_answer(label) or "صعوبة كبيرة" in label for label in alternatives)
    return _COMMUNICATING_LOT_SCORE if is_lot else _COMMUNICATING_CANNOT_SCORE


def _answer_matches(pattern: "re.Pattern", alternatives: List[str]) -> bool:
    for label in alternatives:
        answer = normalize_answer(label).rstrip(".")
        # As in _lookup_score: the end of the question can come first.
        if pattern.match(answer) or pattern.match(answer.rsplit(". ", 1)[-1]):
            return True
    return False


def _is_severe_difficulty(alternatives: List[str]) -> bool:
    return _answer_matches(_SEVERE_DIFFICULTY, alternatives)


def _is_mild_difficulty(alternatives: List[str]) -> bool:
    return _answer_matches(_MILD_DIFFICULTY, alternatives)


# Numbers that aren't scores: quantities (the bank's number questions are
# left out too), contact and ID numbers, places, row numbers and an earlier
# total. "Income" alone isn't here: "Main source of income" can be scored.
_NOT_A_SCORE = re.compile(
    r"\bage\b|how old|\bbirth|(?:household|family) size|how many (?:people|persons|members|days)|\bnumber of days\b"
    r"|(?:monthly|average|total|weekly|daily|yearly|annual).*\b(?:income|salary|expens\w*|spending)"
    r"|\b(?:income|salary) (?:amount|in)\b|how much|\bamount\b|\bprice\b|\busd\b|\blbp\b"
    r"|\bphone|\bmobile|\btelephone|whatsapp|contact number"
    r"|\bid (?:number|no|card)\b|\b(?:case|file|registration|unhcr|beneficiary|respondent|questionnaire|form) (?:id|number|no|code)\b"
    r"|latitude|longitude|altitude|\bgps\b|\byear\b|\bdate\b|how far|\bdistance\b|\barea of\b|\bpercent"
    r"|كم عمر|العمر|الميلاد|حجم الأسرة|عدد (?:أفراد|الأفراد|أيام|الأيام)|كم يوم"
    r"|الدخل الشهري|متوسط الدخل|المبلغ|هاتف|الهاتف|الجوال|واتساب|رقم (?:الهوية|الملف|التسجيل|الحالة|المستفيد)"
    r"|خط (?:العرض|الطول)|تاريخ|المسافة|كم تبعد|المساحة|نسبة"
    r"|^(?:#|no|nb|id|index|code|serial(?: number)?|total(?: score)?|م|رقم|الرقم|المجموع)$"
)
# A phone or ID number under a name the words above don't know.
_LONGEST_SCORE_DIGITS = 4


def _bank_questions_by_kind() -> Tuple[Set[str], Set[str]]:
    """The bank's number questions, and its questions with a choice list -
    whose numbers can only be scores, whatever the question is about."""
    kinds: Dict[str, Set[str]] = {"number": set(), "select": set()}
    for row in _bank_rows():
        kind = str(row.get("qtype") or "").split(" ")[0].lower()
        if kind in kinds:
            kinds[kind].update(question_key(row[c]) for c in ("question_en", "question_ar") if row.get(c))
    return kinds["number"], kinds["select"]


def _score_number(answer: object) -> Optional[float]:
    number = _number(answer)
    return number if number is not None and abs(number) < 10 ** _LONGEST_SCORE_DIGITS else None  # nan, inf: None


def _already_scored(
    question_keys: List[str], answers: List[object], number_questions: Set[str], choice_questions: Set[str]
) -> bool:
    """A question answered only with numbers - scored before the file was
    uploaded - rather than a quantity such as the household size."""
    if not answers or any(_score_number(answer) is None for answer in answers):
        return False
    # "in": a form's label can hold the question in both languages.
    named = lambda bank: any(question in key for key in question_keys for question in bank)
    if named(number_questions):
        return False
    return named(choice_questions) or not any(_NOT_A_SCORE.search(key) for key in question_keys)


# Kobo export columns that are about the submission, not an answer.
_META_COLUMNS = {"start", "end", "today", "deviceid", "username", "simserial", "subscriberid", "phonenumber", "audit"}


def _cell_text(value: object) -> object:
    """An exported cell as an answer: dates as text, 2.0 as "2"."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return value if isinstance(value, str) else str(value)


def read_responses(file_bytes: bytes) -> Tuple[List[dict], List[dict]]:
    """Reads a responses workbook - one row per respondent, one column per
    question, the question in the header (a KoboToolbox "XLS" export with
    labels, or any sheet laid out the same way) - into the
    (questions, submissions) calculate_scores takes. The header is the
    first row with two or more filled cells. Kobo's own columns (_id,
    _uuid, start, end...) and the one-column-per-choice copies of a
    pick-several question ("Question/Choice", 1 or 0) are left out."""
    sheets = _read_sheets(file_bytes)
    rows = next((rows for _name, rows in sheets if any(rows)), [])
    header_index = next(
        (i for i, row in enumerate(rows[:_HEADER_SEARCH_ROWS]) if sum(1 for c in row or () if _header_text(c)) >= 2),
        None,
    )
    if header_index is None:
        raise ScoringError("The responses file has no header row with the questions.")

    headers = [_header_text(cell) for cell in rows[header_index]]
    header_set = set(headers)
    questions: List[dict] = []
    for index, header in enumerate(headers):
        if not header or header.startswith("_") or header.lower() in _META_COLUMNS or header.lower().startswith("meta/"):
            continue
        if header.lower().endswith("instanceid"):
            continue
        # The choice itself can contain a "/", so match on the whole prefix.
        if "/" in header and any(header.startswith(f"{other}/") for other in header_set if other):
            continue
        questions.append({"name": f"col{index}", "label": header, "type": None, "choices": {}, "index": index})

    submissions = []
    for row in rows[header_index + 1:]:
        answers = {q["name"]: _cell_text(row[q["index"]]) if q["index"] < len(row) else None for q in questions}
        if any(value is not None for value in answers.values()):
            submissions.append(answers)
    if not questions or not submissions:
        raise ScoringError("No responses were found in the file - it needs a header row of questions and one row per respondent.")
    for q in questions:
        del q["index"]
    return questions, submissions


def calculate_scores(
    questions: List[dict],  # [{"name": ..., "label": ...}, ...] in form order
    submissions: List[dict],  # raw Kobo submission dicts
    rules_lookup: Dict[object, float],  # from parse_scoring_rules: per answer, and per (question, answer)
) -> dict:
    """Matches every submission's answers against the answer/score reference.

    Returns {
      "columns": [...],            # ordered output column headers
      "rows": [...],                # one dict per respondent, keyed by `columns`
      "unmatched": [...],           # [{"respondent": n, "question": ..., "answer": ...}]
      "summary": {"respondents", "questions", "matched", "unmatched", "already_scored"},
    }
    Every value is JSON-safe (str/float/int/None) for both the API preview
    and as the source data for the downloadable workbook.
    """
    flattened = [_flatten(submission) for submission in submissions]

    # Question labels aren't guaranteed unique (unlike their XLSForm
    # `name`) - disambiguate any repeats so columns never collide and
    # silently overwrite each other.
    seen_labels: Dict[str, int] = {}
    resolved: List[Tuple[dict, str]] = []  # (question, unique column label)
    for q in questions:
        label = q["label"] or q["name"]
        if label in seen_labels:
            seen_labels[label] += 1
            label = f"{label} ({q['name']})"
        else:
            seen_labels[label] = 1
        resolved.append((q, label))

    # A question's answers only get replaced with scores if it's actually
    # scorable - free-text fields (names, notes...) whose answers never
    # appear in the reference are left as-is instead of being flagged
    # "Unmatched" on every row. For select_one/select_multiple this is
    # checked against the question's full defined choice list (not just
    # what was submitted), since that's known from the form itself; every
    # other type falls back to checking what was actually submitted.
    has_rules: Dict[str, bool] = {}
    question_keys = {label: _question_keys(q) for q, label in resolved}
    for q, label in resolved:
        if q.get("type") in ("select_one", "select_multiple") and q.get("choices"):
            has_rules[label] = any(
                _lookup_score(question_keys[label], _choice_alternatives(q, name), rules_lookup) is not None
                for name in q["choices"]
            )
        else:
            has_rules[label] = any(
                all(
                    _lookup_score(question_keys[label], part, rules_lookup) is not None
                    for part in _plain_answer_parts(question_keys[label], str(flat.get(q["name"])), rules_lookup)
                )
                for flat in flattened
                if flat.get(q["name"]) not in (None, "")
            )

    number_questions, choice_questions = _bank_questions_by_kind()
    already_scored = [
        label for q, label in resolved
        if not has_rules[label] and q.get("type") in (None, "integer") and _already_scored(
            question_keys[label],
            [flat[q["name"]] for flat in flattened if flat.get(q["name"]) not in (None, "")],
            number_questions,
            choice_questions,
        )
    ]

    columns: List[str] = [label for _, label in resolved]
    columns.append("Total Score")

    rows: List[dict] = []
    unmatched: List[dict] = []
    matched_count = 0
    unmatched_count = 0

    for i, flat in enumerate(flattened, start=1):
        row: Dict[str, object] = {}
        total = 0.0
        severe_difficulty = False

        for q, label in resolved:
            answer = flat.get(q["name"])

            if label in already_scored and answer not in (None, ""):
                row[label] = _score_number(answer)
                total += row[label]
                continue
            if not has_rules[label]:
                row[label] = answer if answer not in (None, "") else None
                continue

            labels = _resolve_labels(q, answer)
            if labels and q.get("type") not in ("select_one", "select_multiple"):
                labels = _plain_answer_parts(question_keys[label], labels[0][0], rules_lookup)
            if not labels:
                row[label] = None  # question wasn't answered - nothing to score
                continue

            matched_sum = 0.0
            severe_here = False
            communicating = any(_COMMUNICATING.search(key) for key in question_keys[label])
            unmatched_labels: List[str] = []
            for alternatives in labels:
                points = _lookup_score(question_keys[label], alternatives, rules_lookup)
                if points is None:
                    unmatched_labels.append(alternatives[0])
                elif _is_severe_difficulty(alternatives):
                    if communicating:
                        matched_sum += _communicating_score(alternatives)
                    else:
                        severe_here = True
                elif communicating or not _is_mild_difficulty(alternatives):
                    matched_sum += points

            if unmatched_labels:
                # At least one selection (or the whole answer, for a plain
                # question) has no matching rule - flag it rather than
                # silently scoring it as 0, and don't credit the rest of
                # this cell's matches to the total until it's corrected.
                row[label] = f"{UNMATCHED_LABEL}: {', '.join(unmatched_labels)}"
                unmatched_count += len(unmatched_labels)
                for u in unmatched_labels:
                    unmatched.append({"respondent": i, "question": label, "answer": u})
            else:
                row[label] = matched_sum + (SEVERE_DIFFICULTY_SCORE if severe_here else 0.0)
                total += matched_sum
                severe_difficulty = severe_difficulty or severe_here
                matched_count += len(labels)

        if severe_difficulty:
            total += SEVERE_DIFFICULTY_SCORE
        row["Total Score"] = total
        rows.append(row)

    return {
        "columns": columns,
        "rows": rows,
        "unmatched": unmatched,
        "summary": {
            "respondents": len(submissions),
            "questions": len(questions),
            "matched": matched_count,
            "unmatched": unmatched_count,
            "already_scored": already_scored,  # questions added to the total as they were
        },
    }


def build_results_workbook(columns: List[str], rows: List[dict]) -> bytes:
    """Builds the downloadable .xlsx: one row per respondent, with each
    scored question's answer replaced by its matched score and a Total
    Score column last. Matched scores are tinted green, unmatched answers
    amber, the Total Score column gets its own permanent highlight plus a
    red-to-green heat map, and everything else keeps the usual banding."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Scored results"

    last_col = len(columns)
    last_row = _FIRST_DATA_ROW + len(rows) - 1
    total_col = columns.index("Total Score") + 1 if "Total Score" in columns else None

    style.add_title_banner(
        ws,
        title="Amel Association — Scored Results",
        subtitle=f"Generated on {datetime.now():%B %d, %Y} · {len(rows)} respondent(s)",
        last_col=last_col,
        title_row=_TITLE_ROW,
        subtitle_row=_SUBTITLE_ROW,
    )

    for col_index, header in enumerate(columns, start=1):
        ws.cell(row=_HEADER_ROW, column=col_index, value=header)
    style.style_header_row(ws, _HEADER_ROW, last_col, wrap=True, height=40)

    for row_index, row in enumerate(rows, start=_FIRST_DATA_ROW):
        for col_index, header in enumerate(columns, start=1):
            value = style.clean_value(row.get(header))
            cell = ws.cell(row=row_index, column=col_index, value=value)
            cell.font = style.body_font()
            is_number = isinstance(value, (int, float))
            cell.alignment = Alignment(
                horizontal="right" if is_number else "left", vertical="center", wrap_text=False
            )
            if col_index == total_col and is_number:
                cell.number_format = "0.00"

    # Base layer: light zebra striping on every column except Total Score,
    # which carries its own permanent highlight instead.
    style.band_rows(
        ws,
        first_row=_FIRST_DATA_ROW,
        last_row=last_row,
        first_col=1,
        last_col=last_col,
        skip_cols=(total_col,) if total_col else (),
    )

    # Per-cell overrides on top of the banding: a matched/scored answer is
    # tinted green, an unmatched one amber (with its explanatory text kept
    # visible), and the Total Score column always tinted + bold, regardless
    # of row parity.
    for row_index, row in enumerate(rows, start=_FIRST_DATA_ROW):
        for col_index, header in enumerate(columns, start=1):
            value = row.get(header)
            cell = ws.cell(row=row_index, column=col_index)
            if col_index == total_col:
                cell.fill = style.fill(style.TINT_BLUE)
                cell.font = style.body_font(bold=True, color=style.NAVY)
            elif isinstance(value, str) and value.startswith(UNMATCHED_LABEL):
                cell.fill = style.fill(style.TINT_AMBER)
                cell.font = style.body_font(italic=True, color=style.AMBER_TEXT)
            elif isinstance(value, (int, float)):
                cell.fill = style.fill(style.TINT_GREEN)

    style.border_range(ws, first_row=_HEADER_ROW, last_row=last_row, first_col=1, last_col=last_col)

    for col_index, header in enumerate(columns, start=1):
        # Headers are full question labels and already wrap, so column width
        # is sized to the (short, numeric-or-brief) answers instead - a long
        # question shouldn't force a comically wide column.
        style.autosize_by_content(
            ws,
            column=col_index,
            header="",
            values=[row.get(header) for row in rows],
            min_width=12,
            max_width=40,
        )

    if total_col and last_row >= _FIRST_DATA_ROW:
        style.add_score_color_scale(ws, column=total_col, first_row=_FIRST_DATA_ROW, last_row=last_row)

    ws.freeze_panes = f"A{_FIRST_DATA_ROW}"
    ws.auto_filter.ref = f"A{_HEADER_ROW}:{get_column_letter(last_col)}{last_row}"
    style.setup_print(ws, header_row=_HEADER_ROW, last_col=last_col, last_row=last_row)

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
