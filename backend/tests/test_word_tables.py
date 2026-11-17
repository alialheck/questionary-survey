"""Word forms laid out as tables (pre_post_export's table reader): "Label:"
cells, a rating grid (Poor / Ok / Great + "Overall rating/10"), a
"Comments:" box - like an interview evaluation form.

Run from backend/:  python -m unittest tests.test_word_tables -v
"""

import io
import os
import tempfile
import unittest

from docx import Document
from openpyxl import load_workbook

from app import pre_post_export

try:  # optional: also check the result converts the way KoboToolbox converts it
    from pyxform.xls2xform import convert
except ImportError:
    convert = None

CRITERIA = [
    "Does her/his availability align with the training schedule?",
    "How are their interpersonal skills? (Friendly-interactive-kind)",
]


def _interview_docx(scale=("Poor", "Ok", "Great", "Overall rating/10"), header=None, comments="Comments:"):
    """The interview evaluation layout: a 2x2 header table, a bold title, a
    rating grid, a comments box."""
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    cells = header or ["Candidate Name:", "Date/time of interview:", "Interviewed for job role: trainer", "Department: livelihood"]
    for cell, text in zip([c for row in table.rows for c in row.cells], cells):
        cell.text = text
    doc.add_paragraph().add_run("Interview Evaluation").bold = True
    grid = doc.add_table(rows=2 + len(CRITERIA), cols=1 + len(scale))
    grid.rows[0].cells[0].text = "University:"
    for column, text in enumerate(scale, start=1):
        grid.rows[1].cells[column].text = text
    for row, criterion in enumerate(CRITERIA, start=2):
        grid.rows[row].cells[0].text = criterion
    doc.add_table(rows=1, cols=1).rows[0].cells[0].text = comments
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _preview(data):
    _language, questions = pre_post_export.preview_uploaded_file(data, "form.docx")
    return questions


class InterviewFormTest(unittest.TestCase):
    def test_reads_every_field(self):
        questions = _preview(_interview_docx())
        self.assertEqual([(q["section"], q["answer_type"], q["text"]) for q in questions], [
            ("General", "text", "Candidate Name"),
            ("General", "datetime", "Date/time of interview"),
            ("General", "text", "Interviewed for job role"),
            ("General", "text", "Department"),
            ("Interview Evaluation", "text", "University"),
            ("Interview Evaluation", "single_choice", CRITERIA[0]),
            ("Interview Evaluation", "numeric", f"{CRITERIA[0]} - Overall rating/10"),
            ("Interview Evaluation", "single_choice", CRITERIA[1]),
            ("Interview Evaluation", "numeric", f"{CRITERIA[1]} - Overall rating/10"),
            ("Interview Evaluation", "text", "Comments"),
        ])

    def test_values_scale_scores_and_comments(self):
        questions = {q["text"]: q for q in _preview(_interview_docx())}
        self.assertEqual(questions["Interviewed for job role"]["default"], "trainer")
        self.assertEqual(questions["Department"]["default"], "livelihood")
        self.assertIsNone(questions["Candidate Name"]["default"])
        rating = questions[CRITERIA[0]]
        self.assertEqual((rating["choices"], rating["appearance"]), (["Poor", "Ok", "Great"], "likert"))
        self.assertEqual(questions[f"{CRITERIA[0]} - Overall rating/10"]["range"], [0, 10])
        self.assertEqual((questions["Comments"]["appearance"], questions["Comments"]["required"]), ("multiline", False))

    def test_xlsform_has_types_defaults_and_checks(self):
        xlsx = pre_post_export.build_xlsform_bytes(_interview_docx(), "form.docx")
        ws = load_workbook(io.BytesIO(xlsx))["survey"]
        header = [c.value for c in ws[1]]
        rows = [dict(zip(header, values)) for values in ws.iter_rows(min_row=2, values_only=True)]
        by_label = {row["label"]: row for row in rows if row["label"]}
        self.assertNotIn("Full name", by_label)  # "Candidate Name" already asks who it is
        self.assertEqual(by_label["Date/time of interview"]["type"], "datetime")
        self.assertEqual(by_label["Interviewed for job role"]["default"], "trainer")
        self.assertEqual(by_label[CRITERIA[0]]["appearance"], "likert")
        self.assertEqual(by_label[f"{CRITERIA[0]} - Overall rating/10"]["constraint"], ". >= 0 and . <= 10")
        self.assertEqual((by_label["Comments"]["appearance"], by_label["Comments"]["required"]), ("multiline", None))
        if convert is not None:
            path = os.path.join(tempfile.mkdtemp(), "form.xlsx")
            with open(path, "wb") as handle:
                handle.write(xlsx)
            convert(xlsform=path, validate=False)  # raises if pyxform rejects it

    def test_arabic_form(self):
        data = _interview_docx(
            scale=("ضعيف", "جيد", "ممتاز", "التقييم من 10"),
            header=["اسم المرشح:", "التاريخ والوقت:", "الوظيفة: مدرب", "القسم: سبل العيش"],
            comments="ملاحظات:",
        )
        questions = {q["text_ar"] or q["text"]: q for q in _preview(data)}  # criteria stay English here
        self.assertEqual(questions["التاريخ والوقت"]["answer_type"], "datetime")
        self.assertEqual(questions["الوظيفة"]["default"], "مدرب")
        self.assertEqual(questions[CRITERIA[0]]["choices"] or questions[CRITERIA[0]]["choices_ar"], ["ضعيف", "جيد", "ممتاز"])
        self.assertEqual(questions[f"{CRITERIA[0]} - التقييم من 10"]["range"], [0, 10])
        self.assertEqual(questions["ملاحظات"]["appearance"], "multiline")


class OtherTablesTest(unittest.TestCase):
    def test_question_and_choices_in_cells_still_read_as_text(self):
        doc = Document()
        table = doc.add_table(rows=2, cols=1)
        table.rows[0].cells[0].text = "1. Do you keep a household budget?"
        table.rows[1].cells[0].text = "a. Yes\nb. No"
        doc.add_paragraph("2. How many meals did you eat yesterday?")
        buffer = io.BytesIO()
        doc.save(buffer)
        questions = _preview(buffer.getvalue())
        self.assertEqual([(q["text"], q["choices"]) for q in questions], [
            ("Do you keep a household budget?", ["Yes", "No"]),
            ("How many meals did you eat yesterday?", []),
        ])


if __name__ == "__main__":
    unittest.main()
