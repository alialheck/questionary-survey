"""The Pre/Post page: turns a one-off uploaded file (Excel, Word, or PDF)
straight into a KoboToolbox XLSForm - either as a download or a direct
submission - without ever touching the question bank database or saving
the upload to disk. Nothing here persists anything: every function takes
bytes in and returns bytes/objects out, all in memory, for exactly one
request.

Excel is parsed properly (same column layout as the Question Bank
workbook: Section EN/AR, Question EN/AR, Answer options EN/AR, Type,
Notes - matched by flexible header names, not fixed positions, since this
is someone's own file, not the bank's own workbook). Word and PDF are
best-effort, but do look for the common exam-style layout these uploads
actually use: a numbered line ("1.", "١.") starts a question and the
lettered lines right after it ("أ.", "a)", ...) become that question's
answer choices, with boldness as a secondary cue for headings that carry
no marker at all. Anything that isn't recognised as a marker is treated
as wrapped continuation text of whatever came before it.
"""

from __future__ import annotations

import re
from datetime import datetime
from io import BytesIO
from typing import Dict, List, Optional, Tuple

import openpyxl
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from . import localization
from . import ollama_split
from . import xlsform_adapter
from .indicator_models import IndicatorQuestion, Language, QuestionLogic
from .xlsform_adapter import questions_to_xlsform_nodes
from .xlsform_export import build_xlsform_workbook

SUPPORTED_EXTENSIONS = (".xlsx", ".xls", ".docx", ".pdf", ".pptx")


class PrePostParseError(Exception):
    """The uploaded file couldn't be turned into any questions at all -
    wrong file type, unreadable, or no usable rows/text found."""


# ---------------------------------------------------------------------------
# Shared row -> IndicatorQuestion conversion (mirrors indicator_bank_loader's
# conventions so a Pre/Post export looks and behaves like every other one)
# ---------------------------------------------------------------------------

_ANSWER_TYPE_MAP = {
    "select one": "single_choice",
    "select multiple": "multi_choice",
    "number": "numeric",
    "text": "text",
    "date": "date",
    "datetime": "datetime",
    "date and time": "datetime",
    "time": "time",
}


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "item"


def _answer_type(qtype: Optional[str]) -> str:
    """Maps a raw "Type" cell to an AnswerType; unrecognised or blank
    defaults to free text rather than dropping the question, since a
    one-off upload is far less likely to follow the bank's exact wording."""
    key = (qtype or "").split("/")[0].strip().lower()
    if key == "note":
        return "note"  # not answerable - the caller skips these
    return _ANSWER_TYPE_MAP.get(key, "text")


def _parse_options(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    text = str(raw).strip()
    parts = text.split("\n") if "\n" in text else text.split("/")
    return [p.strip() for p in parts if p.strip()]


class _Row(dict):
    """A plain dict of the fields every parser (Excel/Word/PDF) produces,
    with attribute-style .get defaults so downstream code doesn't need to
    special-case which parser a row came from."""


def _rows_to_questions(rows: List[dict]) -> Tuple[List[IndicatorQuestion], Dict[str, str]]:
    """Same shape as indicator_bank_loader._build_from_rows, minus the
    sector/database bookkeeping this feature deliberately doesn't have -
    every row's Section becomes both its sector and its one indicator
    group, exactly like the question bank does."""
    questions: List[IndicatorQuestion] = []
    group_names: Dict[str, str] = {}
    group_ids: Dict[str, str] = {}  # section text -> group id

    for i, row in enumerate(rows, start=1):
        section = (row.get("section_en") or "").strip() or "General"
        section_ar = row.get("section_ar")
        if section not in group_ids:
            # Arabic section names all slugify to "item" - number them instead.
            slug = _slugify(section)
            group_ids[section] = slug if slug != "item" and slug not in group_names else f"section-{len(group_ids) + 1}"
        group_id = group_ids[section]
        group_names.setdefault(group_id, section)

        answer_type = _answer_type(row.get("qtype"))
        if answer_type == "note":
            continue

        options_en = _parse_options(row.get("options_en"))
        options_ar = _parse_options(row.get("options_ar"))
        is_choice = answer_type in ("single_choice", "multi_choice")
        is_free_form = answer_type in ("numeric", "text")

        questions.append(
            IndicatorQuestion(
                id=f"row{i}",
                sector_id=group_id,
                indicator_group_id=group_id,
                indicator=section,
                indicator_ar=section_ar,
                text=row["question_en"],
                text_ar=row.get("question_ar"),
                answer_type=answer_type,
                suggested_answers=options_en if is_choice else [],
                suggested_answers_ar=options_ar if is_choice else [],
                hint=row.get("options_en") if is_free_form else None,
                hint_ar=row.get("options_ar") if is_free_form else None,
                notes=row.get("notes"),
                default=row.get("default"),
                appearance=row.get("appearance"),
                required=row.get("required", True),
                range_min=row.get("range_min"),
                range_max=row.get("range_max"),
            )
        )

    return questions, group_names


# ---------------------------------------------------------------------------
# Excel: flexible header-name matching (this is someone's own workbook, not
# the bank's - it won't necessarily have the exact same sheet name or a
# header on row 3, so columns are found by their label, not their position).
# ---------------------------------------------------------------------------

_HEADER_ALIASES: Dict[str, List[str]] = {
    "section_en": ["section", "section (en)", "section (english)"],
    "section_ar": ["القسم", "section (ar)", "section (arabic)"],
    "question_en": ["question", "question (en)", "question (english)"],
    "question_ar": ["السؤال (عربي)", "السؤال", "question (ar)", "question (arabic)"],
    "options_en": [
        "answer options (english)", "answer options", "answer options (en)",
        "options", "options (en)", "suggested answers", "suggested answer choices",
    ],
    "options_ar": ["الخيارات (عربي)", "الخيارات", "answer options (ar)", "answer options (arabic)", "options (ar)"],
    "qtype": ["type / النوع", "type", "answer type", "question type", "النوع"],
    "notes": ["notes / ملاحظات", "notes", "note", "ملاحظات"],
}


def _normalize_header(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _match_header_columns(header_row: tuple) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for idx, raw in enumerate(header_row):
        norm = _normalize_header(raw)
        if not norm:
            continue
        for field, aliases in _HEADER_ALIASES.items():
            if field not in mapping and norm in aliases:
                mapping[field] = idx
                break
    return mapping


def _parse_excel(file_bytes: bytes) -> List[dict]:
    try:
        wb = openpyxl.load_workbook(BytesIO(file_bytes), data_only=True)
    except Exception as error:
        raise PrePostParseError(f"Could not read the Excel file: {error}") from error

    ws = wb.worksheets[0]
    all_rows = list(ws.iter_rows(values_only=True))
    if not all_rows:
        raise PrePostParseError("The Excel file is empty.")

    # The header can be on the very first row, or a few rows down (a title
    # banner above it, blank rows, ...) - use the first row that contains a
    # recognisable "Question" column.
    header_index = None
    columns: Dict[str, int] = {}
    for i, row in enumerate(all_rows[:10]):
        candidate = _match_header_columns(row)
        if "question_en" in candidate:
            header_index = i
            columns = candidate
            break

    if header_index is None:
        raise PrePostParseError(
            'Could not find a "Question" column in the first few rows of the Excel file. '
            "Expected the same layout as the Question Bank workbook "
            "(Section, Question, Answer options, Type, Notes)."
        )

    rows: List[dict] = []
    for raw in all_rows[header_index + 1 :]:
        if raw is None or all(cell is None for cell in raw):
            continue

        def cell(field: str) -> Optional[str]:
            idx = columns.get(field)
            if idx is None or idx >= len(raw):
                return None
            value = raw[idx]
            if value is None:
                return None
            text = str(value).strip()
            return text or None

        question_en = cell("question_en")
        if not question_en:
            continue  # blank/separator row

        rows.append(
            {
                "section_en": cell("section_en"),
                "section_ar": cell("section_ar"),
                "question_en": question_en,
                "question_ar": cell("question_ar"),
                "options_en": cell("options_en"),
                "options_ar": cell("options_ar"),
                "qtype": cell("qtype"),
                "notes": cell("notes"),
            }
        )

    if not rows:
        raise PrePostParseError("No question rows were found under the header row.")
    return rows


# ---------------------------------------------------------------------------
# Word / PDF: best-effort, but structure-aware. These uploads are typically
# exam-style documents where a numbered line is the question and the
# lettered lines right after it are its answer choices ("1. ... / أ. ... /
# ب. ..."), so that pattern is detected instead of turning every single
# line into its own free-text question. Boldness (explicit run.bold in
# Word, the bold font flag in PDF spans) is used only as a fallback cue
# for headings/questions that carry no numbering marker at all.
# ---------------------------------------------------------------------------

# A leading number (Latin or Arabic-Indic digits) marks a question line;
# a single leading letter (Arabic or Latin) marks one of its choices. Both
# require punctuation right after the marker so ordinary prose/words
# aren't mistaken for one.
_QUESTION_MARKER_RE = re.compile(r"^[\(\[]?\s*(?:\d+|[٠-٩]+)\s*[.\)\]\-:۔]\s*(.+)$")
_CHOICE_MARKER_RE = re.compile(r"^[\(\[]?\s*([ء-ي]ـ?|[a-hA-H])\s*[.\)\]\-:]\s*(.+)$")
# Bulleted / tick-box choices: "- Yes", "• Yes", "☐ Yes".
_BULLETS = "-–•▪◦●○◯*☐□"
_BULLET_CHOICE_RE = re.compile(rf"^[{re.escape(_BULLETS)}]\s*(.+)$")
_TICK_BOX_RE = re.compile(r"[☐□○◯]")
# Fill-in blanks: trimmed off the end of a line ("Full name: ______" ->
# "Full name:"); a line left with only an answer label is skipped.
_TRAILING_BLANKS_RE = re.compile(r"[\s_.…]{3,}$")
_ANSWER_LABEL_RE = re.compile(r"^(?:response|answer|الإجابة|الاجابة|الجواب)?\s*[:：]?$", re.IGNORECASE)
# PDF page footers: "Page 3", "Page 3 of 10", "صفحة 3 من 10".
_PAGE_FOOTER_RE = re.compile(r"^(?:page|صفحة)\s*\d+(?:\s*(?:of|/|من)\s*\d+)?$", re.IGNORECASE)

# The order choice letters come in, used to (a) split several choices
# written on one line ("أ. ... ب. ... ج. ...") and (b) notice when a new
# set of choices starts ("أ" / "a" again).
_CHOICE_SEQUENCES = [
    ["أ", "ب", "ج", "د", "ه", "و", "ز", "ح"],
    list("abcdefgh"),
    list("ABCDEFGH"),
]
_FIRST_CHOICE_LETTERS = {"أ", "ا", "a", "A"}

# A choice marker in the middle of a line: preceded by whitespace (or the
# line start) and followed by "." / ")" and a space.
_INLINE_CHOICE_RE = re.compile(r"(?:(?<=\s)|^)[\(\[]?([ء-ي]ـ?|[a-hA-H])\s*[.\)]\s+")


def _normalize_letter(letter: str) -> str:
    letter = letter.rstrip("ـ")
    return "أ" if letter == "ا" else letter


def _split_inline_choices(text: str) -> List[str]:
    """"سؤال؟ أ. نعم ب. لا" -> ["سؤال؟", "أ. نعم", "ب. لا"]. Only splits
    on letters that follow each other in order starting from the first
    one (أ, ب, ج... or a, b, c...), so a stray "b." inside a sentence
    doesn't break it apart. Tick boxes ("☐ Yes ☐ No") split the same way."""
    boxes = list(_TICK_BOX_RE.finditer(text))
    if len(boxes) >= 2:
        cuts = [b.start() for b in boxes] + [len(text)]
        parts = [text[: cuts[0]].strip()] + [text[a:b].strip() for a, b in zip(cuts, cuts[1:])]
        return [p for p in parts if p]

    markers = list(_INLINE_CHOICE_RE.finditer(text))
    for start, first in enumerate(markers):
        letter = _normalize_letter(first.group(1))
        sequence = next((s for s in _CHOICE_SEQUENCES if s[0] == letter), None)
        if sequence is None:
            continue
        picks = [first]
        for marker in markers[start + 1 :]:
            if len(picks) < len(sequence) and _normalize_letter(marker.group(1)) == sequence[len(picks)]:
                picks.append(marker)
        if len(picks) < 2:
            continue
        parts = [text[: picks[0].start()].strip()]
        for this, nxt in zip(picks, picks[1:] + [None]):
            parts.append(text[this.start() : nxt.start() if nxt else len(text)].strip())
        return [p for p in parts if p]
    return [text]


def _line(text: str, bold: bool, kind: Optional[str] = None, first: bool = False, row: Optional[dict] = None) -> dict:
    """One logical line of a Word/PDF upload. `kind` is "question" /
    "choice" when Word's own list numbering already says what the line is
    (its "1." / "a." isn't part of the text then); None means "work it out
    from the text". `first` marks the first item of an auto-lettered list.
    kind "row" carries a finished question `row` read from a Word table."""
    return {"text": text, "bold": bold, "kind": kind, "first": first, "row": row}


def _group_structured_lines(lines: List[dict]) -> List[dict]:
    """Turns a flat list of lines (see _line) into question rows.

    - A numbered line always starts a new question (its marker stripped).
    - A lettered line is a choice of the current question.
    - An unmarked line continues the question text while the question has
      no choices yet. After choices it starts a new question if it's bold
      or ends with "?" / "؟"; otherwise it's held back - if the next line
      starts a fresh set of choices ("أ" / "a" again) it was an unnumbered
      question, if not it was the wrapped end of the last choice.
    - Except: when the numbering starts again at "1." further on, unmarked
      text after a numbered question is the next part's title ("Pre and
      Post-test for Adolescent Girls", "الاستبيان القبلي والبعدي"), not
      the end of that question.
    """
    rows: List[dict] = []
    current: Optional[dict] = None
    tail: List[str] = []  # unmarked lines seen after the current question's choices
    section: Optional[str] = None

    def new_question(text: str, numbered: bool = False, bold: bool = False) -> dict:
        # _heading: what this row is called if it turns out to be a title (see
        # _headings_from_unnumbered) - its leading bold lines, not the
        # instructions after them ("Please choose the answer...:").
        return {"section_en": section, "question_en": text, "qtype": "Text", "_choices": [], "_numbered": numbered,
                "_heading": text, "_heading_open": bold and not text.endswith((":", "："))}

    def add_to_heading(text: str, bold: bool) -> None:
        if current.get("_heading_open") and bold and not text.endswith((":", "：")):
            current["_heading"] += " " + text
        else:
            current["_heading_open"] = False

    def attach_tail() -> None:
        if tail and current is not None and current["_choices"]:
            current["_choices"][-1] += " " + " ".join(tail)
        tail.clear()

    def flush() -> None:
        attach_tail()
        if current is None:
            return
        choices = current.pop("_choices")
        if choices:
            current["qtype"] = "Select one"
            current["options_en"] = "\n".join(choices)
        rows.append(current)

    expanded: List[dict] = []
    for line in lines:
        if line["kind"]:
            expanded.append(line)
            continue
        for piece in _split_inline_choices(line["text"].strip()):
            expanded.append(_line(piece, line["bold"]))

    # For each line: the number of the next numbered question after it (None if unknown / none).
    next_numbers: List[Optional[int]] = [None] * len(expanded)
    upcoming: Optional[int] = None
    for index in range(len(expanded) - 1, -1, -1):
        next_numbers[index] = upcoming
        line = expanded[index]
        if line["kind"] == "question":
            upcoming = None  # Word's own numbering - the number isn't in the text
        elif line["kind"] is None:
            number = _question_number(line["text"].strip())
            if number is not None:
                upcoming = number

    for index, line in enumerate(expanded):
        if line["kind"] == "row":  # a question already read from a Word table - kept in place
            flush()
            current = None
            rows.append({**line["row"], "section_en": section, "_numbered": True})
            continue
        text = _TRAILING_BLANKS_RE.sub("", line["text"]).strip()
        if _ANSWER_LABEL_RE.match(text) or _PAGE_FOOTER_RE.match(text):
            continue

        kind, choice_text, is_first = line["kind"], text, line["first"]
        if kind == "question":
            question_text = text
        elif kind is None:
            question_match = _QUESTION_MARKER_RE.match(text)
            choice_match = None if question_match else _CHOICE_MARKER_RE.match(text)
            bullet_match = None if question_match or choice_match else _BULLET_CHOICE_RE.match(text)
            if question_match:
                kind, question_text = "question", question_match.group(1).strip()
            elif choice_match:
                kind, choice_text = "choice", choice_match.group(2).strip()
                is_first = _normalize_letter(choice_match.group(1)) in _FIRST_CHOICE_LETTERS
            elif bullet_match:
                kind, choice_text = "choice", bullet_match.group(1).strip()

        restarts = (
            current is not None and current["_numbered"] and kind is None
            and next_numbers[index] == 1 and not text.endswith(("?", "؟"))
        )
        if kind == "heading":
            flush()
            current, section = None, text
        elif kind == "question":
            flush()
            current = new_question(question_text, numbered=True, bold=line["bold"])
        elif restarts:
            flush()
            current = new_question(text, bold=line["bold"])
        elif kind == "choice":
            if current is None:
                current = new_question(choice_text)  # a lettered line with no question before it
                continue
            if current["_choices"] and is_first and tail:
                # A new set of choices after unmarked text: that text was
                # a question without a number.
                question_text = " ".join(tail)
                tail.clear()
                flush()
                current = new_question(question_text)
            attach_tail()
            current["_choices"].append(choice_text)
        elif current is None:
            current = new_question(text, bold=line["bold"])
        elif not current["_choices"]:
            current["question_en"] += " " + text
            add_to_heading(text, line["bold"])
        elif line["bold"] or text.endswith(("?", "؟")):
            flush()
            current = new_question(text, bold=line["bold"])
        else:
            tail.append(text)

    flush()
    return _headings_from_unnumbered(rows)


def _headings_from_unnumbered(rows: List[dict]) -> List[dict]:
    """In a document whose questions are numbered, an unnumbered line with
    no choices that sits right before a numbered question is a title or
    section heading ("Household composition"), not a question - it becomes
    the section of the questions that follow, until the next Word heading."""
    if sum(1 for r in rows if r["_numbered"]) < 2:
        for r in rows:
            _drop_row_markers(r)
        return rows

    result: List[dict] = []
    override: Optional[str] = None
    override_under: Optional[str] = None  # the Word heading the title sits under
    headings_used = set()  # Word headings that already have questions under them
    for i, row in enumerate(rows):
        next_row = rows[i + 1] if i + 1 < len(rows) else None
        is_heading = (
            not row["_numbered"]
            and row["qtype"] == "Text"
            and next_row is not None
            and next_row["_numbered"]
        )
        if is_heading:
            # Right under a fresh Word heading it's that heading's instructions
            # ("Please choose the answer..."), not a new title.
            if not (row.get("section_en") and row["section_en"] not in headings_used):
                override, override_under = row.get("_heading") or row["question_en"], row.get("section_en")
            continue
        headings_used.add(row.get("section_en"))
        if override is not None and row.get("section_en") != override_under:
            override = None  # a newer Word heading took over
        if override is not None:
            row["section_en"] = override
        _drop_row_markers(row)
        result.append(row)
    return result


def _drop_row_markers(row: dict) -> None:
    for key in ("_numbered", "_heading", "_heading_open"):
        row.pop(key, None)


_QUESTION_NUMBER_RE = re.compile(r"^[\(\[]?\s*(\d+|[٠-٩]+)\s*[.\)\]\-:۔]")


def _question_number(text: str) -> Optional[int]:
    """1 for "1. ...", "(1) ..." or "١. ..."; None for a line that isn't a numbered question."""
    match = _QUESTION_NUMBER_RE.match(text)
    if not match:
        return None
    return int(match.group(1).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))


# Word's automatic list numbering: the "1." / "a." is drawn by Word, not
# stored in the paragraph text, so read the list's number format instead.
_LETTER_FORMATS = {
    "lowerLetter", "upperLetter", "arabicAlpha", "arabicAbjad", "lowerRoman", "upperRoman",
    "hindiVowels", "hindiConsonants", "bullet",
}


def _numbering_formats(document) -> Dict[Tuple[str, str], str]:
    """(numId, ilvl) -> numFmt ("decimal", "lowerLetter", "bullet", ...)."""
    try:
        numbering = document.part.numbering_part.element
    except (KeyError, NotImplementedError, AttributeError):
        return {}
    abstract: Dict[Tuple[str, str], str] = {}
    for abstract_num in numbering.findall(qn("w:abstractNum")):
        abstract_id = abstract_num.get(qn("w:abstractNumId"))
        for lvl in abstract_num.findall(qn("w:lvl")):
            fmt = lvl.find(qn("w:numFmt"))
            if fmt is not None:
                abstract[(abstract_id, lvl.get(qn("w:ilvl")))] = fmt.get(qn("w:val"))
    formats: Dict[Tuple[str, str], str] = {}
    for num in numbering.findall(qn("w:num")):
        ref = num.find(qn("w:abstractNumId"))
        if ref is None:
            continue
        for (abstract_id, ilvl), fmt in abstract.items():
            if abstract_id == ref.get(qn("w:val")):
                formats[(num.get(qn("w:numId")), ilvl)] = fmt
    return formats


def _num_pr(paragraph):
    """The paragraph's list settings - set on the paragraph itself, or
    inherited from its style (e.g. Word's "List Number" style)."""
    ppr = paragraph._p.pPr
    if ppr is not None and ppr.numPr is not None:
        return ppr.numPr
    style = paragraph.style
    while style is not None:
        style_ppr = style.element.pPr
        if style_ppr is not None and style_ppr.numPr is not None:
            return style_ppr.numPr
        style = style.base_style
    return None


def _list_info(paragraph, formats: Dict[Tuple[str, str], str]) -> Tuple[Optional[str], Optional[str]]:
    """("question" | "choice" | None, numId) for a Word list paragraph."""
    num_pr = _num_pr(paragraph)
    if num_pr is None or num_pr.numId is None or num_pr.numId.val == 0:
        return None, None
    num_id = str(num_pr.numId.val)
    ilvl = str(num_pr.ilvl.val) if num_pr.ilvl is not None else "0"
    fmt = formats.get((num_id, ilvl))
    if fmt is None or fmt == "none":
        return None, None
    if fmt in _LETTER_FORMATS or ilvl != "0":
        return "choice", num_id
    return "question", num_id


def _paragraph_lines(paragraph) -> List[Tuple[str, bool]]:
    """A paragraph split on its line breaks (Shift+Enter), each piece with
    its own boldness - many exam documents put all of a question's choices
    in one paragraph separated only by line breaks."""
    pieces: List[Tuple[str, bool]] = []
    text, bold = "", True
    for run in paragraph.runs:
        for i, chunk in enumerate(run.text.split("\n")):
            if i:
                pieces.append((text, bold))
                text, bold = "", True
            if chunk.strip():
                bold = bold and bool(run.bold)
            text += chunk
    pieces.append((text, bold))
    pieces = [(t, b) for t, b in pieces if t.strip()]

    # Runs don't include hyperlink text in every python-docx version; fall
    # back to the paragraph's full text if the runs missed something.
    if "".join(t for t, _ in pieces).split() != paragraph.text.replace("\n", " ").split():
        is_bold = bool(paragraph.runs) and all(r.bold for r in paragraph.runs if r.text.strip())
        pieces = [(t, is_bold) for t in paragraph.text.splitlines() if t.strip()]
    return pieces


def _table_paragraphs(table):
    """A table's paragraphs in reading order - for tables that aren't a form
    layout (e.g. each question and its choices in cells), read like text."""
    # Merged cells repeat across the row. Keep the cell elements themselves:
    # an id() of one that was already freed can be reused by another cell.
    seen = set()
    for row in table.rows:
        for cell in row.cells:
            if cell._tc in seen:
                continue
            seen.add(cell._tc)
            yield from cell.paragraphs


def _iter_blocks(document):
    """("paragraph", Paragraph) / ("table", Table) in reading order."""
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield "paragraph", Paragraph(child, document)
        elif child.tag == qn("w:tbl"):
            yield "table", Table(child, document)


# Word forms laid out as tables: "Label:" cells to fill in, rating grids
# (criteria down the side, Poor / Ok / Great / "Rating /10" across the top)
# and a "Comments:" box. _table_question_rows turns those into real fields;
# a table it doesn't recognise as one is read paragraph by paragraph instead.
_LABEL_CELL_RE = re.compile(r"^(?P<label>[^:：\n]{1,100}?)\s*[:：]\s*(?P<value>.*)$", re.S)
_BLANK_VALUE_RE = re.compile(r"^[\s_.…\-]*$")
_SCORE_HEADER_RE = re.compile(r"(?:/|out of|من)\s*\d+|\b(?:score|rating|marks?|points?|grade)\b|درجة|علامة|تقييم", re.I)
_SCORE_MAX_RE = re.compile(r"(?:/|out of|من)\s*(\d+)", re.I)
_DATETIME_LABEL_RE = re.compile(r"\bdate\s*(?:/|and|&)\s*time\b|\bdatetime\b|التاريخ\s*(?:و|/)\s*الوقت|تاريخ\s*(?:و|/)\s*وقت", re.I)
_DATE_LABEL_RE = re.compile(r"\bdate\b|تاريخ", re.I)
_TIME_LABEL_RE = re.compile(r"\btime\b|الوقت|الساعة", re.I)
_NUMBER_LABEL_RE = re.compile(r"\bage\b|how many|number of|العمر|عدد", re.I)
_COMMENT_LABEL_RE = re.compile(r"comment|remark|note|observation|ملاحظ|تعليق", re.I)
_TICK_RE = re.compile(r"^[\s✓✔☐□☑☒xX○●◯]*$")  # an empty grid cell, or one with a box/tick in it


def _table_grid(table) -> List[List[Tuple[object, str]]]:
    """Each row as [(cell element, text)], one entry per grid column - a
    merged cell repeats as the same element, so columns line up across rows.
    (The elements themselves, not id()s: keeping them alive keeps them distinct.)"""
    return [[(cell._tc, re.sub(r"\s+", " ", cell.text).strip()) for cell in row.cells] for row in table.rows]


def _is_numbered(text: str) -> bool:
    """A "1. ..." question or "a. ..." choice line - exam-style text, not a form field."""
    return bool(_QUESTION_MARKER_RE.match(text) or _CHOICE_MARKER_RE.match(text))


def _field_row(label: str, value: str = "") -> dict:
    """A "Label: value" cell -> a question row. Dates/times/ages get their
    own types; text after the colon becomes the pre-filled answer."""
    label, value = label.strip(), ("" if _BLANK_VALUE_RE.match(value or "") else value.strip())
    if _DATETIME_LABEL_RE.search(label):
        qtype = "Datetime"
    elif _DATE_LABEL_RE.search(label):
        qtype = "Date"
    elif _TIME_LABEL_RE.search(label):
        qtype = "Time"
    elif _NUMBER_LABEL_RE.search(label):
        qtype = "Number"
    else:
        qtype = "Text"
    row = {"question_en": label, "qtype": qtype}
    if value and qtype in ("Text", "Number"):
        row["default"] = value
    if qtype == "Text" and _COMMENT_LABEL_RE.search(label):
        row.update({"appearance": "multiline", "required": False})
    return row


def _scale_header(grid: List[List[Tuple[object, str]]], index: int) -> Optional[List[Tuple[int, str]]]:
    """[(column, header)] if row `index` heads a rating grid: two or more
    short headers after the first column, and at least one row below it with
    text in the first column and nothing (or just a tick) in the others."""
    row = grid[index]
    headers, seen = [], {row[0][0]}
    for column, (cell, text) in enumerate(row[1:], start=1):
        if cell in seen:
            continue
        seen.add(cell)
        if text:
            if len(text) > 40 or text.endswith((":", "：")):
                return None
            headers.append((column, text))
    if len(headers) < 2:
        return None
    below = grid[index + 1:]
    if not any(r[0][1] and all(_TICK_RE.match(t) for _cell, t in r[1:]) for r in below):
        return None
    return headers


def _grid_rows(question: str, headers: List[Tuple[int, str]]) -> List[dict]:
    """One grid row -> a rating question over the scale columns (Poor / Ok /
    Great), plus a number question per score column ("Overall rating/10",
    checked against 0..10)."""
    choices = [text for _column, text in headers if not _SCORE_HEADER_RE.search(text)]
    rows = []
    if choices:
        rows.append({"question_en": question, "qtype": "Select one", "options_en": "\n".join(choices), "appearance": "likert"})
    for _column, text in headers:
        if not _SCORE_HEADER_RE.search(text):
            continue
        top = _SCORE_MAX_RE.search(text)
        row = {"question_en": f"{question} - {text}", "qtype": "Number"}
        if top:
            row.update({"range_min": 0, "range_max": float(top.group(1))})
        rows.append(row)
    return rows


_NUMBER_LIST_RE = re.compile(r"^[\d٠-٩\s,،;\-–/&]*\d[\d٠-٩\s,،;\-–/&]*$|^[\d٠-٩\s,،;\-–/&و]*[٠-٩][\d٠-٩\s,،;\-–/&و]*$")


def _is_question_key(grid: List[List[Tuple[object, str]]]) -> bool:
    """A table that only says which question numbers go together - a header,
    then "Area | 1, 2, 3" rows - is a scoring key for the questions around it."""
    body = grid[1:]
    return bool(body) and all(
        row[0][1] and all(_NUMBER_LIST_RE.match(text) for _cell, text in row[1:] if text) and any(text for _c, text in row[1:])
        for row in body
    )


def _table_question_rows(table) -> Optional[List[dict]]:
    """A Word table laid out as a form -> its question rows in reading order;
    None when the table isn't one (then it's read as plain text)."""
    grid = _table_grid(table)
    if not grid or not any(text for row in grid for _cell, text in row):
        return None
    if _is_question_key(grid):
        return []  # nothing to ask - leave it out
    rows: List[dict] = []
    headers = None
    used = set()
    for index, row in enumerate(grid):
        first_cell, first = row[0]
        rest = [(cell, text) for cell, text in row[1:] if cell is not first_cell]
        if headers is None:
            headers = _scale_header(grid, index)
            if headers is not None:
                used.update(cell for cell, _text in row)
                continue
        elif first and all(_TICK_RE.match(text) for _cell, text in rest):
            numbered = _QUESTION_MARKER_RE.match(first)  # "1. Communication skills" -> "Communication skills"
            rows.extend(_grid_rows(numbered.group(1).strip() if numbered else first, headers))
            used.update(cell for cell, _text in row)
            continue
        # Any other row: every filled cell must be a "Label:" cell, or a lone
        # label with blank cells after it - otherwise this isn't a form table
        # (e.g. an exam with "1. question" / "a. choice" in its cells).
        for column, (cell, text) in enumerate(row):
            if cell in used or not text:
                continue
            used.add(cell)
            if _is_numbered(text):
                return None
            match = _LABEL_CELL_RE.match(text)
            if match:
                rows.append(_field_row(match.group("label"), match.group("value")))
            elif column == 0 and rest and all(not t or _BLANK_VALUE_RE.match(t) for _cell, t in rest):
                rows.append(_field_row(text))
            else:
                return None
    return rows or None


def _parse_docx(file_bytes: bytes) -> List[dict]:
    try:
        document = Document(BytesIO(file_bytes))
    except Exception as error:
        raise PrePostParseError(f"Could not read the Word file: {error}") from error

    formats = _numbering_formats(document)
    lines: List[dict] = []
    last_choice_list: Optional[str] = None
    # Open headings by level, so a section keeps its parents: Heading 1 "Women"
    # + Heading 2 "Pre-test" -> section "Women - Pre-test" (the Separate-forms
    # step needs both to tell the women's pre-test from the girls').
    # Same-level headings with nothing between them are one title split over
    # several lines ("الاستبيان" / "القبلي والبعدي" / "للفتيات المراهقات").
    open_headings: List[Tuple[int, str]] = []
    last_heading_level: Optional[int] = None
    paragraphs = []
    for kind, block in _iter_blocks(document):
        if kind == "table":
            table_rows = _table_question_rows(block)
            if table_rows is not None:
                paragraphs.append(table_rows)
            else:
                paragraphs.extend(_table_paragraphs(block))
        else:
            paragraphs.append(block)

    for paragraph in paragraphs:
        if isinstance(paragraph, list):  # questions read from a form table
            lines.extend(_line("", False, "row", row=row) for row in paragraph)
            last_heading_level = None
            continue
        style_name = (paragraph.style.name if paragraph.style is not None else "").lower()
        if style_name.startswith(("heading", "title")) and paragraph.text.strip():
            text = paragraph.text.strip()
            if style_name.startswith("title"):  # the document's own title - not a parent of its sections
                open_headings, last_heading_level = [], None
                lines.append(_line(text, True, "heading"))
                continue
            level_match = re.search(r"\d+", style_name)
            level = int(level_match.group()) if level_match else 1
            if level == last_heading_level and open_headings:
                text = f"{open_headings[-1][1]} {text}"
            open_headings = [(lvl, t) for lvl, t in open_headings if lvl < level] + [(level, text)]
            lines.append(_line(" - ".join(t for _lvl, t in open_headings), True, "heading"))
            last_heading_level = level
            continue
        if paragraph.text.strip():
            last_heading_level = None
        kind, num_id = _list_info(paragraph, formats)
        for i, (text, bold) in enumerate(_paragraph_lines(paragraph)):
            if kind and i == 0:
                first = kind == "choice" and num_id != last_choice_list
                lines.append(_line(text, bold, kind, first))
                if kind == "choice":
                    last_choice_list = num_id
            else:
                lines.append(_line(text, bold))

    rows = _group_structured_lines(lines)
    if not rows:
        raise PrePostParseError("No text paragraphs were found in the Word file.")
    return rows


def _span_is_bold(span: dict) -> bool:
    flags = span.get("flags") or 0
    font = (span.get("font") or "").lower()
    return bool(flags & 16) or "bold" in font


# PowerPoint: each slide's text read top to bottom, left to right, like a Word
# document - the slide title is the section heading (a new slide always starts
# a new block), numbered bullets ("1.", "2.") are questions, lettered or
# indented bullets are their choices, and tables go through the same
# form-table reader as Word's.


def _pptx_list_kind(paragraph) -> Optional[str]:
    """"question" / "choice" when the bullet itself says so (PowerPoint draws
    the "1." / "a." - it isn't in the text), else None."""
    from pptx.oxml.ns import qn as pptx_qn

    ppr = paragraph._p.pPr
    numbering = ppr.find(pptx_qn("a:buAutoNum")) if ppr is not None else None
    if numbering is not None:
        return "question" if (numbering.get("type") or "").startswith("arabic") and paragraph.level == 0 else "choice"
    return "choice" if paragraph.level > 0 else None


def _pptx_shapes(shapes):
    """Every shape on a slide - inside groups too - in reading order."""
    flat = []
    for shape in shapes:
        if shape.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
            flat.extend(_pptx_shapes(shape.shapes))
        else:
            flat.append(shape)
    return sorted(flat, key=lambda shape: ((shape.top or 0) // 50000, shape.left or 0))  # ~same row, then left to right


def _pptx_paragraph_lines(paragraphs) -> List[dict]:
    lines: List[dict] = []
    previous_kind = None
    for paragraph in paragraphs:
        text = "".join(run.text for run in paragraph.runs).strip() or paragraph.text.strip()
        if not text:
            continue
        runs = [run for run in paragraph.runs if run.text.strip()]
        bold = bool(runs) and all(run.font.bold for run in runs)
        kind = _pptx_list_kind(paragraph)
        for i, piece in enumerate(t for t in text.splitlines() if t.strip()):  # Shift+Enter line breaks
            piece_kind = kind if i == 0 else None
            lines.append(_line(piece, bold, piece_kind, first=piece_kind == "choice" and previous_kind != "choice"))
            previous_kind = piece_kind or previous_kind
    return lines


def _parse_pptx(file_bytes: bytes) -> List[dict]:
    try:
        from pptx import Presentation
    except ImportError as error:  # pragma: no cover - environment issue, not a code path we expect to hit
        raise PrePostParseError(
            "PowerPoint reading isn't available on this server (the python-pptx library isn't installed) - "
            "try a Word, Excel or PDF file instead."
        ) from error
    try:
        presentation = Presentation(BytesIO(file_bytes))
    except Exception as error:
        raise PrePostParseError(f"Could not read the PowerPoint file: {error}") from error

    lines: List[dict] = []
    for slide in presentation.slides:
        title_shape = slide.shapes.title
        title = re.sub(r"\s+", " ", title_shape.text_frame.text).strip() if title_shape is not None else ""
        if title:
            lines.append(_line(title, True, "heading"))
        for shape in _pptx_shapes(slide.shapes):
            if shape is title_shape:
                continue
            if shape.has_text_frame:
                lines.extend(_pptx_paragraph_lines(shape.text_frame.paragraphs))
            elif getattr(shape, "has_table", False) and shape.has_table:
                table_rows = _table_question_rows(shape.table)
                if table_rows is not None:
                    lines.extend(_line("", False, "row", row=row) for row in table_rows)
                else:
                    for row in shape.table.rows:
                        for cell in row.cells:
                            lines.extend(_pptx_paragraph_lines(cell.text_frame.paragraphs))

    rows = _group_structured_lines(lines)
    if not rows:
        raise PrePostParseError("No text was found in the PowerPoint file.")
    return rows


def _parse_pdf(file_bytes: bytes) -> List[dict]:
    try:
        import pymupdf
    except ImportError as error:  # pragma: no cover - environment issue, not a code path we expect to hit
        raise PrePostParseError(
            "PDF parsing isn't available on this server (the PyMuPDF library isn't installed) - "
            "try an Excel or Word file instead."
        ) from error

    try:
        lines: List[dict] = []
        with pymupdf.open(stream=file_bytes, filetype="pdf") as doc:
            for page in doc:
                for block in page.get_text("dict").get("blocks", []):
                    for line in block.get("lines", []):
                        spans = line.get("spans", [])
                        text = "".join(span.get("text", "") for span in spans).strip()
                        if not text:
                            continue
                        is_bold = bool(spans) and all(_span_is_bold(s) for s in spans)
                        lines.append(_line(text, is_bold))
    except Exception as error:
        raise PrePostParseError(f"Could not read the PDF file: {error}") from error

    rows = _group_structured_lines(lines)
    if not rows:
        raise PrePostParseError("No text was found in the PDF file (it may be a scanned image, not real text).")
    return rows


# ---------------------------------------------------------------------------
# Language correction. Word/PDF uploads have no language awareness at all
# (see the parsers above) - a fully-Arabic document ends up with its text
# sitting in the English fields. This straightens that out so the rest of
# the page (and the exported form) sees it under the right language.
# ---------------------------------------------------------------------------

_ARABIC_RE = re.compile(r"[؀-ۿݐ-ݿ]")


def _looks_arabic(text: Optional[str]) -> bool:
    return bool(text) and bool(_ARABIC_RE.search(text))


def _reassign_arabic_fields(
    questions: List[IndicatorQuestion], group_names: Dict[str, str]
) -> Tuple[List[IndicatorQuestion], Dict[str, str]]:
    """Moves Arabic text out of an English field and into its `_ar`
    counterpart wherever that counterpart is still empty - this is just
    fixing which field holds what, not adding any new text."""
    fixed: List[IndicatorQuestion] = []
    for q in questions:
        update: Dict[str, object] = {}
        if _looks_arabic(q.text) and not q.text_ar:
            update["text"], update["text_ar"] = "", q.text
        if not q.suggested_answers_ar and q.suggested_answers and any(_looks_arabic(c) for c in q.suggested_answers):
            update["suggested_answers"], update["suggested_answers_ar"] = [], q.suggested_answers
        if _looks_arabic(q.hint) and not q.hint_ar:
            update["hint"], update["hint_ar"] = None, q.hint
        if _looks_arabic(q.indicator) and not q.indicator_ar:
            update["indicator"], update["indicator_ar"] = "", q.indicator
        fixed.append(q.model_copy(update=update) if update else q)

    fixed_group_names = dict(group_names)
    seen: set = set()
    for q in fixed:
        gid = q.indicator_group_id
        if gid in seen:
            continue
        seen.add(gid)
        if not q.indicator and q.indicator_ar:
            fixed_group_names[gid] = q.indicator_ar
    return fixed, fixed_group_names


def _detect_language(questions: List[IndicatorQuestion]) -> Language:
    """The default when the page's EN / AR / EN+AR buttons weren't used:
    whatever the (post-reassignment) questions actually contain - English
    only, Arabic only, or both if the file itself had both for at least one
    question."""
    has_en = any(q.text for q in questions)
    has_ar = any(q.text_ar for q in questions)
    if has_en and has_ar:
        return "both"
    if has_ar:
        return "ar"
    return "en"


def parse_uploaded_file(file_bytes: bytes, filename: str) -> Tuple[List[IndicatorQuestion], Dict[str, str]]:
    """Dispatches by file extension and returns (questions, group_names) -
    the same shape `_load_selection()` produces for the main builder, ready
    for `questions_to_xlsform_nodes()`. Raises PrePostParseError with a
    message safe to show the user on anything that goes wrong."""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xls")):
        rows = _parse_excel(file_bytes)
    elif name.endswith(".docx"):
        rows = _parse_docx(file_bytes)
    elif name.endswith(".pdf"):
        rows = _parse_pdf(file_bytes)
    elif name.endswith(".pptx"):
        rows = _parse_pptx(file_bytes)
    else:
        raise PrePostParseError("Unsupported file type - upload an Excel (.xlsx), Word (.docx), PowerPoint (.pptx) or PDF file.")

    questions, group_names = _rows_to_questions(rows)
    if not questions:
        raise PrePostParseError("The file was read, but no answerable questions were found in it.")
    return questions, group_names


# Several files at once: (file bytes, filename) per upload, in upload order.
Upload = Tuple[bytes, str]


def file_stem(filename: str) -> str:
    """"Interview evaluation.docx" -> "Interview evaluation" - a file's form title."""
    return re.sub(r"\.(?:xlsx|xls|docx|pdf|pptx)$", "", (filename or "").strip(), flags=re.I) or "Form"


def _parse_uploads(uploads: List[Upload]) -> Tuple[List[IndicatorQuestion], Dict[str, str], Dict[str, int]]:
    """Every upload parsed (Arabic moved into the _ar fields), as one list in
    upload order - (questions, group_names, file_of: question id -> upload
    index). With several files, question and section ids get the file's
    number in front ("f2_row3") so two files' "row3" or "General" never clash."""
    questions: List[IndicatorQuestion] = []
    group_names: Dict[str, str] = {}
    file_of: Dict[str, int] = {}
    for index, (file_bytes, filename) in enumerate(uploads):
        try:
            file_questions, file_groups = parse_uploaded_file(file_bytes, filename)
        except PrePostParseError as error:
            if len(uploads) == 1:
                raise
            raise PrePostParseError(f"{filename}: {error}") from error
        file_questions, file_groups = _reassign_arabic_fields(file_questions, file_groups)
        if len(uploads) > 1:
            prefix = f"f{index + 1}_"
            file_questions = [
                q.model_copy(update={
                    "id": prefix + q.id,
                    "sector_id": prefix + q.sector_id,
                    "indicator_group_id": prefix + q.indicator_group_id,
                })
                for q in file_questions
            ]
            file_groups = {prefix + group_id: name for group_id, name in file_groups.items()}
        questions.extend(file_questions)
        group_names.update(file_groups)
        file_of.update((q.id, index) for q in file_questions)
    return questions, group_names, file_of


def preview_uploaded_file(file_bytes: bytes, filename: str) -> Tuple[Language, List[dict]]:
    return preview_uploads([(file_bytes, filename)])


def preview_uploads(uploads: List[Upload]) -> Tuple[Language, List[dict]]:
    """A JSON-safe preview of what was parsed - so the page can show the
    person what it found before they commit to generating or submitting
    anything. Purely transient, like everything else here.

    Returns both languages' text/choices for every question, so the page
    can switch between EN / AR / EN+AR without re-reading the file, plus
    the language detected from the file(s) (the buttons' starting value).
    "file" is the index of the upload each question came from."""
    questions, group_names, file_of = _parse_uploads(uploads)

    language = _detect_language(questions)
    return language, [
        {
            "id": q.id,
            "file": file_of[q.id],
            "section": group_names.get(q.indicator_group_id, q.indicator_group_id),
            "answer_type": q.answer_type,
            "text": q.text or "",
            "text_ar": q.text_ar or "",
            "choices": q.suggested_answers,
            "choices_ar": q.suggested_answers_ar,
            "indicator": q.indicator or "",
            "indicator_ar": q.indicator_ar or "",
            "hint": localization.pick(q.hint, q.hint_ar, language),
            "default": q.default,
            "appearance": q.appearance,
            "required": q.required,
            "range": [q.range_min, q.range_max] if q.range_min is not None or q.range_max is not None else None,
        }
        for q in questions
    ]


def split_uploaded_file(file_bytes: bytes, filename: str) -> Tuple[List[dict], List[str]]:
    return split_uploads([(file_bytes, filename)])


def split_uploads(uploads: List[Upload]) -> Tuple[List[dict], List[str]]:
    """Asks the local Ollama model which forms the uploads hold (e.g.
    women's and girls' pre- and post-tests, in English and Arabic - in one
    document or spread over several files) - (forms, notes), see
    ollama_split.split_documents. Each form says which file ("file": upload
    index) it starts in; English and Arabic versions pair up across files
    too. Raises ollama_split.OllamaError if the model can't help."""
    questions, group_names, file_of = _parse_uploads(uploads)
    documents = [
        ([q for q in questions if file_of[q.id] == index], group_names, file_stem(filename))
        for index, (_bytes, filename) in enumerate(uploads)
    ]
    return ollama_split.split_documents(documents)


def _merge_translations(questions: List[IndicatorQuestion], translations: Dict[str, str]) -> List[IndicatorQuestion]:
    """English question + its Arabic twin from the Arabic version of the same
    form (`translations`: English id -> Arabic id) -> one bilingual question
    under the English id. The Arabic twins themselves drop out."""
    if not translations:
        return questions
    by_id = {q.id: q for q in questions}
    twins = set()
    merged: List[IndicatorQuestion] = []
    for q in questions:
        arabic = by_id.get(translations.get(q.id, ""))
        if arabic is None:
            merged.append(q)
            continue
        twins.add(arabic.id)
        merged.append(q.model_copy(update={
            "text_ar": q.text_ar or arabic.text_ar or arabic.text,
            "suggested_answers_ar": q.suggested_answers_ar or arabic.suggested_answers_ar or arabic.suggested_answers,
            "hint_ar": q.hint_ar or arabic.hint_ar or arabic.hint,
            "indicator_ar": q.indicator_ar or arabic.indicator_ar or arabic.indicator,
        }))
    return [q for q in merged if q.id not in twins]


# What the page's AI translation may fill in on a question: page name -> field.
_FILLABLE = {
    "text": "text", "text_ar": "text_ar",
    "choices": "suggested_answers", "choices_ar": "suggested_answers_ar",
    "indicator": "indicator", "indicator_ar": "indicator_ar",
}


def _fill_missing(questions: List[IndicatorQuestion], filled: Dict[str, dict]) -> List[IndicatorQuestion]:
    """Puts the page's AI translations (question id -> {"text_ar": ...,
    "choices_ar": [...], ...}) into the fields the file left empty. Anything
    the file itself has stays; translated choices only go in when there are
    as many as the other language has, since the form pairs them by position."""
    if not filled:
        return questions
    result = []
    for q in questions:
        update: Dict[str, object] = {}
        for key, field in _FILLABLE.items():
            value = (filled.get(q.id) or {}).get(key)
            if not value or getattr(q, field):
                continue
            if field.startswith("suggested_answers"):
                other = q.suggested_answers_ar if field == "suggested_answers" else q.suggested_answers
                if not isinstance(value, list) or len(value) != len(other or []):
                    continue
                value = [str(choice) for choice in value]
            else:
                value = str(value)
            update[field] = value
        result.append(q.model_copy(update=update) if update else q)
    return result


def build_xlsform_bytes(file_bytes: bytes, filename: str, **options) -> bytes:
    return build_xlsform_from_uploads([(file_bytes, filename)], **options)


def build_xlsform_from_uploads(
    uploads: List[Upload],
    order: Optional[List[str]] = None,
    logic: Optional[Dict[str, QuestionLogic]] = None,
    language: Optional[Language] = None,
    title: Optional[str] = None,
    form_number: Optional[int] = None,
    translations: Optional[Dict[str, str]] = None,
    filled: Optional[Dict[str, dict]] = None,
) -> bytes:
    """Parses the upload and returns ready-to-download/submit XLSForm
    bytes. Nothing from the upload is written to disk or the database -
    the parsed questions exist only for the lifetime of this call. The
    export's language is auto-detected from what the questions actually
    contain (see `_detect_language()`) unless `language` ("en" / "ar" /
    "both", from the page's language buttons) says otherwise. A side the
    file doesn't have falls back to the other one, the same as the
    Livelihood builder.

    `order` and `logic` carry whatever reordering/skip-logic/"Other"
    edits were made in the browser after the initial preview - the file
    is re-parsed fresh every time (same ids each time, since they're
    assigned by row position), then reordered and annotated to match.
    `order` also picks the questions: when the document was split into
    several forms, each form is built from just its own question ids, with
    its own `title`, and `form_number` keeps the form_ids apart (Kobo
    won't deploy two forms with the same form_id). `translations` (English
    question id -> Arabic question id) joins a document's English and Arabic
    versions of a question into one bilingual question. With several
    uploads, `order` can mix questions from any of them (see _parse_uploads).
    `filled` carries the page's AI translations for whatever the file is
    missing in the chosen language (see _fill_missing)."""
    questions, _group_names, _file_of = _parse_uploads(uploads)
    questions = _merge_translations(questions, translations or {})
    questions = _fill_missing(questions, filled or {})

    if order:
        by_id = {q.id: q for q in questions}
        questions = [by_id[qid] for qid in order if qid in by_id]

    language = language or _detect_language(questions)

    # Group labels aren't stored per-question the way text/choices are -
    # build (name_en, name_ar) per group from its first question, now that
    # reassignment may have moved its indicator text to indicator_ar.
    # Questions stay un-localized here (raw text/text_ar,
    # suggested_answers/suggested_answers_ar) - questions_to_xlsform_nodes
    # itself picks the label(s) per question, keeping English and Arabic
    # separate for a "both" export instead of merging them into one string.
    group_name_pairs: Dict[str, Tuple[str, Optional[str]]] = {}
    for q in questions:
        group_name_pairs.setdefault(q.indicator_group_id, (q.indicator, q.indicator_ar))

    nodes = questions_to_xlsform_nodes(questions, group_name_pairs, logic=logic, language=language)
    nodes = xlsform_adapter.with_respondent_name(nodes, language)
    return build_xlsform_workbook(
        nodes,
        form_title=(title or "").strip() or "Pre/Post - " + " + ".join(name for _bytes, name in uploads),
        form_id=f"pre_post_{datetime.now():%Y%m%d_%H%M%S}" + (f"_{form_number}" if form_number else ""),
        version=f"{datetime.now():%Y%m%d%H%M}",
        languages=xlsform_adapter.kobo_languages(language),
    )
