"""Immediate Generation with several files at once: ids stay apart, each
file can be its own form, and "Separate forms with AI" asks the model once.

Run from backend/:  python -m unittest tests.test_multiple_uploads -v
"""

import io
import unittest
from unittest import mock

from docx import Document
from openpyxl import load_workbook

from app import ollama_split, pre_post_export


def _docx(*paragraphs, bold_titles=()):
    doc = Document()
    for text in paragraphs:
        if text in bold_titles:
            doc.add_paragraph().add_run(text).bold = True
        else:
            doc.add_paragraph(text)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


SURVEY = _docx("1. How old are you?", "2. Do you work?", "a. Yes", "b. No")
WOMEN_GIRLS = _docx(
    "Women - Pre-test", "1. Do you keep a budget?", "a. Yes", "b. No",
    "Girls - Pre-test", "1. Do you go to school?", "a. Yes", "b. No",
    bold_titles=("Women - Pre-test", "Girls - Pre-test"),
)
UPLOADS = [(SURVEY, "Household survey.docx"), (WOMEN_GIRLS, "Pre tests.docx")]


class MultipleUploadsTest(unittest.TestCase):
    def test_each_file_keeps_its_own_ids(self):
        _language, questions = pre_post_export.preview_uploads(UPLOADS)
        self.assertEqual([(q["file"], q["id"]) for q in questions], [
            (0, "f1_row1"), (0, "f1_row2"), (1, "f2_row1"), (1, "f2_row2"),
        ])

    def test_one_file_keeps_plain_ids(self):
        _language, questions = pre_post_export.preview_uploads(UPLOADS[:1])
        self.assertEqual([q["id"] for q in questions], ["row1", "row2"])

    def test_a_form_can_take_questions_from_both_files(self):
        xlsx = pre_post_export.build_xlsform_from_uploads(UPLOADS, order=["f1_row1", "f2_row2"], title="Mixed")
        ws = load_workbook(io.BytesIO(xlsx))["survey"]
        labels = [row[2] for row in ws.iter_rows(min_row=2, values_only=True) if row[0] in ("integer", "text") or str(row[0]).startswith("select")]
        self.assertIn("How old are you?", labels)
        self.assertIn("Do you go to school?", labels)
        self.assertNotIn("Do you work?", labels)

    def test_unreadable_file_is_named_in_the_error(self):
        with self.assertRaises(pre_post_export.PrePostParseError) as caught:
            pre_post_export.preview_uploads([UPLOADS[0], (b"not a pdf", "broken.pdf")])
        self.assertIn("broken.pdf", str(caught.exception))

    def test_split_names_whole_files_after_the_file_and_asks_once(self):
        answers = {
            "Women - Pre-test": {"who": "Women", "who_en": "women", "when": "Pre-test", "when_en": "pre-test"},
            "Girls - Pre-test": {"who": "Girls", "who_en": "girls", "when": "Pre-test", "when_en": "pre-test"},
        }
        with mock.patch.object(ollama_split, "_ask_model", side_effect=lambda titles: answers) as model:
            forms, notes = pre_post_export.split_uploads(UPLOADS)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(notes, [])
        self.assertEqual([(f["file"], f["title"], f["question_ids"]) for f in forms], [
            (0, "Household survey", ["f1_row1", "f1_row2"]),
            (1, "Women - Pre-test", ["f2_row1"]),
            (1, "Girls - Pre-test", ["f2_row2"]),
        ])


if __name__ == "__main__":
    unittest.main()
