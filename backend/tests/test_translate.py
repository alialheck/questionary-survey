"""Immediate Generation: gemma3 translating what a file is missing in the
chosen language, and the form being built with those translations."""

import io
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from app import ollama_translate, pre_post_export


def _ask_with(answers):
    """A stand-in for the model: `answers` maps a source text to its translation."""
    def ask(items, target):
        return {
            number: {"text": answers.get(item["text"], item["text"]),
                     "choices": [answers.get(choice, choice) for choice in item["choices"]]}
            for number, item in enumerate(items, start=1)
        }
    return ask


AR = {
    "Do you feel safe?": "هل تشعر بالأمان؟", "Yes": "نعم", "No": "لا",
    "How old are you?": "كم عمرك؟", "General": "عام",
}


class TranslateTest(unittest.TestCase):
    def test_translates_text_and_choices(self):
        with patch.object(ollama_translate, "_ask", _ask_with(AR)):
            results, failed = ollama_translate.translate(
                [{"text": "Do you feel safe?", "choices": ["Yes", "No"]}], "ar")
        self.assertEqual(failed, 0)
        self.assertEqual(results, [{"text": "هل تشعر بالأمان؟", "choices": ["نعم", "لا"]}])

    def test_text_copied_back_unchanged_is_asked_again_on_its_own(self):
        calls = []

        def ask(items, target):
            calls.append([item["text"] for item in items])
            if len(calls) == 1:  # first answer copies the question, translates the choices
                return {1: {"text": "Do you feel safe?", "choices": ["نعم", "لا"]}}
            return _ask_with(AR)(items, target)

        with patch.object(ollama_translate, "_ask", ask):
            results, failed = ollama_translate.translate(
                [{"text": "Do you feel safe?", "choices": ["Yes", "No"]}], "ar")
        self.assertEqual(failed, 0)
        self.assertEqual(results[0], {"text": "هل تشعر بالأمان؟", "choices": ["نعم", "لا"]})
        self.assertEqual(calls[1], ["Do you feel safe?"])

    def test_wrong_number_of_choices_or_wrong_language_is_not_used(self):
        def ask(items, target):
            return {1: {"text": "Still English", "choices": ["نعم"]}}

        with patch.object(ollama_translate, "_ask", ask):
            results, failed = ollama_translate.translate(
                [{"text": "Do you feel safe?", "choices": ["Yes", "No"]}], "ar")
        self.assertEqual((results, failed), ([None], 1))

    def test_arabic_to_english(self):
        with patch.object(ollama_translate, "_ask", _ask_with({"هل تشعر بالأمان؟": "Do you feel safe?"})):
            results, _failed = ollama_translate.translate([{"text": "هل تشعر بالأمان؟", "choices": []}], "en")
        self.assertEqual(results[0]["text"], "Do you feel safe?")


def _english_workbook() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["Section (English)", "Question (English)", "Answer options (English)", "Type"])
    ws.append(["General", "Do you feel safe?", "Yes\nNo", "Select one"])
    ws.append(["General", "How old are you?", "", "Number"])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _survey_and_choices(xlsx: bytes):
    wb = load_workbook(io.BytesIO(xlsx))
    survey = [row for row in wb["survey"].iter_rows(values_only=True)]
    choices = [row for row in wb["choices"].iter_rows(values_only=True)]
    return survey, choices


class FormWithTranslationsTest(unittest.TestCase):
    def setUp(self):
        self.upload = [(_english_workbook(), "form.xlsx")]
        _language, preview = pre_post_export.preview_uploads(self.upload)
        self.ids = {q["text"]: q["id"] for q in preview}

    def filled(self):
        return {
            self.ids["Do you feel safe?"]: {"text_ar": "هل تشعر بالأمان؟", "choices_ar": ["نعم", "لا"], "indicator_ar": "عام"},
            self.ids["How old are you?"]: {"text_ar": "كم عمرك؟"},
        }

    def test_english_file_becomes_a_bilingual_form(self):
        xlsx = pre_post_export.build_xlsform_from_uploads(self.upload, language="both", filled=self.filled())
        survey, choices = _survey_and_choices(xlsx)
        text = "\n".join(str(cell) for row in survey + choices for cell in row if cell)
        for expected in ("Do you feel safe?", "هل تشعر بالأمان؟", "How old are you?", "كم عمرك؟", "نعم", "Yes", "عام"):
            self.assertIn(expected, text)

    def test_arabic_form_from_an_english_file(self):
        xlsx = pre_post_export.build_xlsform_from_uploads(self.upload, language="ar", filled=self.filled())
        survey, choices = _survey_and_choices(xlsx)
        text = "\n".join(str(cell) for row in survey + choices for cell in row if cell)
        self.assertIn("هل تشعر بالأمان؟", text)
        self.assertIn("نعم", text)

    def test_text_in_the_file_is_never_replaced(self):
        filled = {self.ids["Do you feel safe?"]: {"text": "Overwritten?", "choices": ["A", "B"]}}
        questions, _names, _files = pre_post_export._parse_uploads(self.upload)
        result = pre_post_export._fill_missing(questions, filled)
        q = next(q for q in result if q.id == self.ids["Do you feel safe?"])
        self.assertEqual(q.text, "Do you feel safe?")
        self.assertEqual(q.suggested_answers, ["Yes", "No"])

    def test_choices_that_do_not_line_up_are_left_out(self):
        filled = {self.ids["Do you feel safe?"]: {"choices_ar": ["نعم"]}}
        questions, _names, _files = pre_post_export._parse_uploads(self.upload)
        result = pre_post_export._fill_missing(questions, filled)
        q = next(q for q in result if q.id == self.ids["Do you feel safe?"])
        self.assertFalse(q.suggested_answers_ar)


if __name__ == "__main__":
    unittest.main()
